"""One-shot trusted Scipion viewer form worker. Never started by inventory reads.

Subprocess separation protects the API event loop from crashes/timeouts, not
against malicious plugin code with the server's filesystem/database privileges.
"""
from __future__ import annotations

import ast
from contextlib import contextmanager

from app.backend.api.services.protocol_viewer_settings_service import viewerEvaluationEnabled
from app.backend.api.services.protocol_viewer_condition_contract_service import (
    compileViewerConditionRule, referencedViewerFields,
)
import json
import os
import sys

_MAX_REQUEST = 4096
_MAX_REPLY = 200000
_CONTROL_TYPES = {
    'StringParam': 'text', 'TextParam': 'multiline', 'PathParam': 'text',
    'IntParam': 'integer', 'FloatParam': 'number', 'BooleanParam': 'boolean',
    'EnumParam': 'select', 'NumericRangeParam': 'numeric-range',
    'LabelParam': 'label',
}


def _value(holder):
    if holder is None:
        return None
    value = holder.get() if callable(getattr(holder, 'get', None)) else holder
    if value is None or type(value) in (bool, int, float):
        return value
    return value if type(value) is str and len(value) <= 2048 else None



# Only scalar defaults belonging to the form may participate in visibility
# predicates. Never evaluate Python from a plugin string.
_UNKNOWN_CONDITION = object()


def _safe_condition(expression, values):
    """Three-state, bounded AST interpretation: True, False or None (unknown).

    Accepted: scalar literals, known scalar field names, boolean conjunctions,
    'not', scalar equality/order comparisons, and 'in' / 'not in' a literal
    list or tuple (or a text). No eval, calls, attributes,
    subscripts, arithmetic, comprehension, or imported names.
    """
    if type(expression) is not str or not 0 < len(expression) <= 256:
        return None
    if not isinstance(values, dict) or len(values) > 128:
        return None
    try:
        root = ast.parse(expression, mode='eval')
    except (SyntaxError, ValueError, RecursionError):
        return None
    if len(list(ast.walk(root))) > 40:
        return None

    def read(node, depth=0):
        if depth > 12:
            return _UNKNOWN_CONDITION
        if isinstance(node, ast.Constant):
            if node.value is None or type(node.value) in (str, bool, int, float):
                return node.value if type(node.value) is not str or len(node.value) <= 256 else _UNKNOWN_CONDITION
            return _UNKNOWN_CONDITION
        if isinstance(node, ast.Name):
            value = values.get(node.id, _UNKNOWN_CONDITION)
            return value if value is None or type(value) in (str, bool, int, float) else _UNKNOWN_CONDITION
        if isinstance(node, (ast.List, ast.Tuple)):
            # Only as the right side of 'in' / 'not in', e.g. "mode in [0, 2]"
            if len(node.elts) > 32:
                return _UNKNOWN_CONDITION
            items = tuple(read(item, depth + 1) for item in node.elts)
            if any(item is _UNKNOWN_CONDITION or type(item) is tuple for item in items):
                return _UNKNOWN_CONDITION
            return items
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            item = read(node.operand, depth + 1)
            return not item if type(item) is bool else _UNKNOWN_CONDITION
        if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
            parts = [read(v, depth + 1) for v in node.values]
            if isinstance(node.op, ast.And):
                if False in [v for v in parts if type(v) is bool]:
                    return False
                return True if parts and all(v is True for v in parts) else _UNKNOWN_CONDITION
            if True in [v for v in parts if type(v) is bool]:
                return True
            return False if parts and all(v is False for v in parts) else _UNKNOWN_CONDITION
        if isinstance(node, ast.Compare) and len(node.ops) == len(node.comparators) == 1:
            op = node.ops[0]
            left = read(node.left, depth + 1)
            right = read(node.comparators[0], depth + 1)
            if left is _UNKNOWN_CONDITION or right is _UNKNOWN_CONDITION:
                return _UNKNOWN_CONDITION
            if isinstance(op, (ast.In, ast.NotIn)):
                if type(left) is tuple:
                    return _UNKNOWN_CONDITION
                if type(right) is tuple:
                    found = any(type(left) is type(item) and left == item for item in right)
                elif type(left) is str and type(right) is str:
                    found = left in right
                else:
                    return _UNKNOWN_CONDITION
                return found if isinstance(op, ast.In) else not found
            if type(left) is tuple or type(right) is tuple:
                return _UNKNOWN_CONDITION
            if isinstance(op, (ast.Eq, ast.NotEq)):
                equal = type(left) is type(right) and left == right
                return equal if isinstance(op, ast.Eq) else not equal
            if isinstance(op, (ast.Is, ast.IsNot)):
                if left is None or right is None:
                    same = left is right
                    return same if isinstance(op, ast.Is) else not same
                return _UNKNOWN_CONDITION
            if (type(left) not in (int, float, str) or type(right) not in (int, float, str)
                    or (type(left) is str) != (type(right) is str)):
                return _UNKNOWN_CONDITION
            if isinstance(op, ast.Lt): return left < right
            if isinstance(op, ast.LtE): return left <= right
            if isinstance(op, ast.Gt): return left > right
            if isinstance(op, ast.GtE): return left >= right
        return _UNKNOWN_CONDITION

    result = read(root.body)
    return result if type(result) is bool else None


def capturePreViewerParameterNames(form):
    """Snapshot pre-existing Scipion fields before viewer.setProtocol().

    The actual Form keeps its globally registered parameters in _paramsDict.
    Capturing names rather than filtering section labels preserves any actual
    viewer additions to a section named 'General'.
    """
    params = getattr(form, '_paramsDict', None)
    if not isinstance(params, dict):
        raise ValueError('viewer_form_registry_unavailable')
    return frozenset(name for name in params if type(name) is str)


def _form_condition_values(form):
    """Scalars from the initial definition only; never execute plugin handlers."""
    params = getattr(form, '_paramsDict', None)
    if not isinstance(params, dict):
        return {}
    result = {}
    for name, param in list(params.items())[:128]:
        if type(name) is str and name.isidentifier() and len(name) <= 128:
            default = _value(getattr(param, 'default', None))
            if default is None or type(default) in (str, bool, int, float):
                result[name] = default
    return result



@contextmanager
def captureViewerHiddenDeclarations(element_group_cls=None):
    """Observe original addParam(hidden=...) before Scipion discards kwargs.

    Scoped to the trusted, one-shot child process; the original method is
    restored even if a viewer's setProtocol fails. A missing declaration is
    NEVER proof that hidden=False (plugins may bypass ElementGroup.addParam).
    """
    if element_group_cls is None:
        from pyworkflow.protocol.params import ElementGroup
        element_group_cls = ElementGroup
    original = element_group_cls.addParam
    declarations = {}

    def tracked(group, param_name, ParamClass, **kwargs):
        # Preserve Scipion's original insertion semantics and exception behavior.
        result = original(group, param_name, ParamClass, **kwargs)
        if type(param_name) is str and param_name.isidentifier() and len(param_name) <= 128:
            # A repeated name is ambiguous: do not trust either declaration.
            if param_name in declarations:
                declarations[param_name] = (None, None)
            else:
                declarations[param_name] = (
                    'hidden' in kwargs, kwargs.get('hidden')
                )
        return result

    element_group_cls.addParam = tracked
    try:
        yield declarations
    finally:
        element_group_cls.addParam = original



def serializeRuntimeViewerDefinition(
        form, *, inherited_field_names=None, condition_values=None,
        hidden_declarations=None) -> dict:
    """Capture a bounded, inert subset of Scipion Form; never call handlers."""
    sections = []
    count = omitted = total = 0
    conditional_fields = []
    # None means backwards-compatible serialization for isolated callers.
    inherited = frozenset() if inherited_field_names is None else frozenset(inherited_field_names)
    values = _form_condition_values(form) if condition_values is None else condition_values
    hidden_missing = object()

    def fields(element, section_label, group_label=None):
        nonlocal count, omitted, total
        output = []
        for name, param in element.iterParams():
            # Scipion boilerplate existed before setProtocol; don't even read
            # its default/help/label, and don't count it as an omitted field.
            if type(name) is str and name in inherited:
                continue
            # A Line only puts its params side by side (e.g. a color scale)
            # and is named after its label:
            # they are fields of the enclosing group.
            from pyworkflow.protocol.params import Line
            if isinstance(param, Line):
                output.extend(fields(param, section_label, group_label))
                continue
            if type(name) is not str or not name.isidentifier() or len(name) > 128:
                omitted += 1
                continue
            control = _CONTROL_TYPES.get(type(param).__name__)
            if control is None or len(output) >= 96 or total >= 96:
                omitted += 1
                continue
            label = _value(getattr(param, 'label', None))
            if not isinstance(label, str) or not label or len(label) > 160:
                omitted += 1
                continue
            condition = _value(getattr(param, 'condition', None))
            # A real Scipion Form can contain explicit hidden/condition flags.
            # Unknown hidden flags fail closed; no hidden default is serialized.
            # Some Scipion Param implementations discard plugin-provided
            # `hidden=...` kwargs.  Missing does not mean verified False.
            # Report provenance so a frontend never claims it inspected a
            # hidden attribute which is not present on the runtime object.
            hidden_marker = getattr(param, 'hidden', hidden_missing)
            hidden_available = hidden_marker is not hidden_missing
            if hidden_declarations is not None:
                # Dynamic worker path: a field is safe to show only if its
                # actual addParam call was observed. Direct registry injection
                # and custom uninstrumented constructors fail closed.
                if (not isinstance(hidden_declarations, dict) or
                        name not in hidden_declarations):
                    omitted += 1
                    continue
                declaration = hidden_declarations[name]
                if (not isinstance(declaration, tuple) or len(declaration) != 2 or
                        type(declaration[0]) is not bool):
                    omitted += 1
                    continue
                had_hidden, declared_hidden = declaration
                if had_hidden and type(declared_hidden) is not bool:
                    omitted += 1
                    continue
                # Prefer the witnessed constructor argument over an absent
                # Param.hidden attribute. If the object has its own marker,
                # disagreement is not safe; never override explicit hiding.
                if hidden_available and (type(hidden_marker) is not bool or
                                         hidden_marker is True or
                                         (had_hidden and hidden_marker != declared_hidden)):
                    omitted += 1
                    continue
                hidden_marker = declared_hidden if had_hidden else False
                # This means hidden *provenance* is verified, through the
                # observed call, not necessarily through Param.__dict__.
                hidden_available = True
            if hidden_available and (type(hidden_marker) is not bool or hidden_marker):
                omitted += 1
                continue
            if condition == 'False' or not isinstance(condition, (str, type(None))):
                omitted += 1
                continue
            decision = _safe_condition(condition, values) if condition else True
            # A false *declarative* condition may become true in the browser;
            # a real hidden=True declaration is filtered ABOVE this point.
            # Never publish a literal False field or arbitrary Python syntax.
            rule = compileViewerConditionRule(condition) if condition else None
            refs = referencedViewerFields(rule) if rule is not None else None
            locally_reactive = bool(refs) and hidden_available and decision in (True, False, None)
            if decision is False and not locally_reactive:
                omitted += 1
                continue
            # Visibility is an initial snapshot, not a promise that the
            # condition can be re-evaluated in React. `visible=None` is an
            # explicit unresolved state and never authorizes any action.
            pending = decision is None
            field = {
                'name': name, 'label': label, 'control': control,
                'hasCondition': bool(condition) and pending,
                'visibility': ('conditional-hidden' if decision is False else
                               'pending' if pending else 'visible'),
                'visible': False if decision is False else None if pending else True,
                'hidden': False if hidden_available else None,
                'hiddenAttributeAvailable': hidden_available,
                'pending': pending,
                'readOnly': True,
                'executionAllowed': False,
                'conditionState': (
                    'unmet' if decision is False else
                    'unresolved' if pending else
                    'met' if condition else 'none'
                ),
            }
            help_text = _value(getattr(param, 'help', None))
            if type(help_text) is str:
                field['help'] = help_text
            default = _value(getattr(param, 'default', None))
            if default is not None:
                field['default'] = default
            if control == 'select':
                choices = getattr(param, 'choices', ())
                if not isinstance(choices, (list, tuple)) or not 1 <= len(choices) <= 100:
                    omitted += 1
                    continue
                if any(type(v) not in (str, int, float) or
                       (type(v) is str and len(v) > 160) for v in choices):
                    omitted += 1
                    continue
                field['choices'] = list(choices)
            total += 1
            if locally_reactive:
                conditional_fields.append({
                    'section': section_label, 'group': group_label,
                    'field': field, 'rule': rule,
                })
            if decision is False:
                # Retained ONLY in the sidecar, never in the initial UI fields.
                omitted += 1
                continue
            output.append(field)
            count += 1
        return output

    for section in getattr(form, '_sectionList', ()):
        if len(sections) >= 16:
            omitted += 1
            break
        section_label = _value(getattr(section, 'label', None))
        if type(section_label) is not str or not section_label or len(section_label) > 160:
            omitted += 1
            continue
        result = {'label': section_label, 'fields': [], 'groups': []}
        from pyworkflow.protocol.params import Group
        # Build in the actual section order; Group appears in iterParams.
        for name, param in section.iterParams():
            if isinstance(param, Group):
                label = _value(getattr(param, 'label', None))
                if len(result['groups']) >= 20 or not isinstance(label, str) or not label or len(label) > 160:
                    omitted += 1
                    continue
                group_fields = fields(param, section_label, label)
                if group_fields:
                    result['groups'].append({'label': label, 'fields': group_fields})
            else:
                # Single param wrapper; use the same strict serializer.
                class _One:
                    def iterParams(self):
                        yield name, param
                result['fields'].extend(fields(_One(), section_label))
        if result['fields'] or result['groups']:
            sections.append(result)
    result = {'sections': sections, 'fieldsDiscovered': count, 'omittedFields': omitted}
    if conditional_fields:
        # Only conditions referencing a field which was itself safely
        # serialized may be passed to React. Do not expose expressions about
        # inherited, explicitly hidden, or omitted plugin parameters.
        available = {field['name'] for section in sections for field in
                     (section['fields'] + [f for group in section['groups']
                                          for f in group['fields']])}
        deferred = {item['field']['name'] for item in conditional_fields}
        while True:
            permitted = available | deferred
            removed = {item['field']['name'] for item in conditional_fields
                       if not referencedViewerFields(item['rule']) <= permitted}
            if not removed:
                break
            deferred -= removed
            conditional_fields = [item for item in conditional_fields
                                  if item['field']['name'] not in removed]
        if conditional_fields:
            result['conditionalFields'] = conditional_fields
    return result


def attachStoredOutputs(project, protocol, project_id, protocol_db_id):
    """Attach the protocol's stored outputs, as the desktop project load does.

    Runtime protocols are built without outputs, and viewers read them as
    protocol attributes (e.g. ``self.protocol.outputClasses``). Nothing is
    written: streams are not reopened and the protocol is never stored.
    """
    from app.backend.mapper.postgresql_scipion_item_hydrator import (
        setPostgresqlRuntimeParentReference,
    )
    runtime_mapper = getattr(project, 'mapper', None)
    object_mapper = getattr(runtime_mapper, 'objectMapper', None)
    reader = getattr(object_mapper, 'listProtocolStoredObjects', None)
    select = getattr(runtime_mapper, 'selectRuntimeInputObjectById', None)
    if not callable(reader) or not callable(select):
        return []
    attached = []
    for row in reader(projectId=project_id, protocolDbId=protocol_db_id) or []:
        if row.get('parentObjectId') not in (None, ''):
            continue
        name = str(row.get('path') or row.get('name') or '').strip()
        object_id = row.get('scipionObjId')
        if (not name.isidentifier() or name in attached
                or object_id in (None, '') or getattr(protocol, name, None) is not None):
            continue
        try:
            output = select(int(object_id))
        except Exception:
            output = None
        if output is None:
            continue
        if callable(getattr(output, 'setName', None)):
            output.setName(name)
        setPostgresqlRuntimeParentReference(runtimeObject=output, parent=protocol)
        setattr(protocol, name, output)
        outputs = getattr(protocol, '_outputs', None)
        if outputs is not None and name not in outputs:
            outputs.append(name)
        attached.append(name)
    return attached


def restoreProtocolInputs(mapper, project, protocol, project_id, protocol_id):
    """Resolve the protocol's input pointers, as before running it.

    Uses the protocol worker's own restoration without persisting anything:
    viewers commonly read inputs (e.g. ``self.protocol.inputParticles.get()``).
    """
    from app.backend.runtime.postgresql_protocol_worker import (
        RuntimePostgresqlProtocolWorker,
    )
    restorer = RuntimePostgresqlProtocolWorker(project_id, protocol_id)
    restorer.mapper = mapper
    restorer.project = project
    restorer.protocol = protocol
    restorer.runtimeMapper = getattr(project, 'mapper', None)
    return restorer.restoreExecutionInputs(persistResolvedRefs=False)


class RuntimeViewerContext:
    """A viewer instantiated for one protocol, with its form already defined."""

    def __init__(self, viewer, project, protocol, baseline, hidden_declarations):
        self.viewer = viewer
        self.project = project
        self.protocol = protocol
        self.baseline = baseline
        self.hidden_declarations = hidden_declarations


@contextmanager
def loadRuntimeProtocol(request: dict):
    """Load the project and the protocol of ``request`` (projectId, protocolId, protocolDbId).

    Yields ``(mapper, project, protocol)``. The request identity has already been authorized by the API
    parent; a protocol whose row changed since (another one under its id, another class) is refused.
    """
    from pyworkflow import Config
    from app.backend.api.services.project_service import ProjectService
    from app.backend.database import getMapper
    from app.backend.runtime.project_runtime_repository import ProjectRuntimeRepository

    if Config.getDomain() is None:
        # Plugin protocol and viewer classes are only found through the domain.
        Config.setDomain("pwem")
    project_id, protocol_id = request['projectId'], request['protocolId']
    mapper = getMapper()
    try:
        row = mapper.getProjectProtocolByProtocolId(projectId=project_id, protocolId=protocol_id)
        if (not isinstance(row, dict) or int(row['id']) != request['protocolDbId']
                or int(row['projectId']) != project_id or int(row['protocolId']) != protocol_id):
            raise ValueError('stale_protocol_identity')
        project_path = ProjectRuntimeRepository().getProjectNameById(mapper, project_id)
        if not project_path:
            raise ValueError('missing_project')
        service = ProjectService()
        project = service._loadPostgresqlRuntimeProject(
            mapper=mapper, projectId=project_id, projectPath=project_path)
        protocol = service._getScipionProtocolByScipionId(protocol_id)
        if protocol is None or protocol.getClassName() != row['protocolClassName']:
            raise ValueError('protocol_class_changed')
        yield mapper, project, protocol
    finally:
        try:
            mapper.db.close()
        except Exception:
            pass


def validTarget(target) -> bool:
    """An output of the protocol, or one item of it: what a viewer of objects (not of protocols) shows."""
    return (isinstance(target, dict) and set(target) <= {'outputName', 'itemId'}
            and type(target.get('outputName')) is str and target['outputName'].isidentifier()
            and len(target['outputName']) <= 128
            and (target.get('itemId') is None
                 or (type(target['itemId']) is int and target['itemId'] > 0)))


def pluginClassSet(output):
    """A Set of the web's database as its plugin's own class, read from the Set's file copy.

    The web's Sets are subclasses of the plugin ones, and some viewers check the exact class
    (``type(obj) == SetOfStructROIs``): given the web's Set, they show nothing.
    """
    native_cls = getattr(type(output), '_postgresqlNativeSetClass', None)
    if (not isinstance(native_cls, type) or type(output) is native_cls
            or not callable(getattr(output, 'writeFileCopy', None))):
        return output
    native = native_cls(filename=output.writeFileCopy())
    native.loadAllProperties()
    native.setObjId(output.getObjId())
    native.setObjLabel(output.getObjLabel())
    return native


def targetObject(protocol, target):
    """The output (or its item) a viewer of objects is asked to show."""
    output = getattr(protocol, target['outputName'], None)
    getter = getattr(output, 'get', None)
    if output is not None and not hasattr(output, 'getObjId') and callable(getter):
        output = getter()
    if output is None:
        raise ValueError('target_not_found')
    item_id = target.get('itemId')
    # A single object (not a set) is the one shown, whatever item the page names
    if item_id is None or not callable(getattr(output, 'iterItems', None)):
        return pluginClassSet(output)
    for item in output:
        if item.getObjId() == item_id:
            return item.clone() if callable(getattr(item, 'clone', None)) else item
    raise ValueError('target_not_found')


@contextmanager
def loadRuntimeViewer(request: dict):
    """Load the project, the protocol and the requested viewer with its form.

    The request identity has already been authorized by the API parent.
    """
    from pyworkflow import Config
    from pyworkflow.viewer import ProtocolViewer
    from app.backend.api.services.protocol_viewer_inventory_service import _class_identity

    project_id, protocol_id = request['projectId'], request['protocolId']
    viewer_id = request['viewerId']
    with loadRuntimeProtocol(request) as (mapper, project, protocol):
        # Viewers define their forms and actions from inputs and outputs.
        try:
            restoreProtocolInputs(mapper, project, protocol, project_id, protocol_id)
        except Exception:
            # A viewer that does not read inputs must still open.
            import traceback
            traceback.print_exc(file=sys.stderr)
        attachStoredOutputs(project, protocol, project_id, request['protocolDbId'])
        registry = Config.getDomain().getViewers()
        matches = [cls for cls in registry.values()
                   if isinstance(cls, type) and issubclass(cls, ProtocolViewer)
                   and _class_identity(cls) == viewer_id]
        if len(set(matches)) != 1:
            raise ValueError('viewer_not_registered')
        viewer_cls = matches[0]
        # A viewer of objects (e.g. of an atomic structure) shows one output instead of the protocol
        target = request.get('target')
        viewed = protocol if target is None else targetObject(protocol, target)
        if not any(isinstance(t, type) and isinstance(viewed, t)
                   for t in getattr(viewer_cls, '_targets', ())):
            raise ValueError('viewer_target_mismatch')
        if target is not None and target.get('itemId') is None:
            shown = getattr(protocol, target['outputName'], None)
            if shown is not viewed and hasattr(shown, 'getObjId'):
                # Viewers also look for it among the protocol's outputs (e.g. to list
                # the sets to show), by its plugin class as for the shown Set
                setattr(protocol, target['outputName'], viewed)
        # Trusted installed plugin code runs ONLY in this short-lived child.
        viewer = viewer_cls(project=project, protocol=protocol)
        # Capture BEFORE setProtocol: the Form already contains Scipion's
        # generic Run name / Run mode fields, unrelated to the plugin viewer.
        baseline = capturePreViewerParameterNames(viewer._definition)
        # Observe the original hidden keyword before Scipion's FormElement
        # silently drops it.  No plugin code is run in the API parent.
        with captureViewerHiddenDeclarations() as hidden_declarations:
            viewer.setProtocol(viewed)  # calls dynamic _defineParams
        yield RuntimeViewerContext(viewer, project, protocol, baseline,
                                   hidden_declarations)


def viewerActionNames(viewer):
    """Form fields with a visualize handler: the desktop 'eye' buttons."""
    try:
        names = viewer._getVisualizeDict()
    except Exception:
        return []
    return sorted(name for name in names
                  if type(name) is str and name.isidentifier() and len(name) <= 128)


def viewerWizards(viewer):
    """{field: wizard id}: the wizards the desktop viewer form offers (e.g. a color scale)."""
    from pyworkflow import Config
    from app.backend.api.services.protocol_wizard_runtime_worker import desktopWizards, wizardIdentity
    try:
        wizards = desktopWizards(Config.getDomain(), viewer)
    except Exception:
        return {}
    return {name: wizardIdentity(wizard) for name, wizard in wizards.items()
            if type(name) is str and name.isidentifier() and len(name) <= 128}


def _serialized_field_names(schema):
    names = set()
    for section in schema['sections']:
        names.update(field['name'] for field in section['fields'])
        for group in section['groups']:
            names.update(field['name'] for field in group['fields'])
    names.update(entry['field']['name'] for entry in schema.get('conditionalFields', ()))
    return names


def _evaluate(request: dict) -> dict:
    with loadRuntimeViewer(request) as context:
        schema = serializeRuntimeViewerDefinition(
            context.viewer._definition, inherited_field_names=context.baseline,
            hidden_declarations=context.hidden_declarations)
        fields = _serialized_field_names(schema)
        schema['actions'] = [name for name in viewerActionNames(context.viewer)
                             if name in fields]
        schema['wizards'] = {name: wizardId for name, wizardId in viewerWizards(context.viewer).items()
                             if name in fields}
    return {'ok': True, 'status': 'runtime-preview', 'source': 'isolated-worker',
            'projectId': request['projectId'], 'protocolId': str(request['protocolId']),
            'viewerId': request['viewerId'],
            'webReady': False, 'renderable': False, 'executionAllowed': False,
            **schema}


def main() -> int:
    if (os.environ.get('SCIPION_VIEWER_FORM_CHILD') != '1' or
            not viewerEvaluationEnabled()):
        return 2
    # Worker uses a fixed module, never eval()s request strings.
    raw = sys.stdin.buffer.read(_MAX_REQUEST + 1)
    if len(raw) > _MAX_REQUEST:
        return 2
    try:
        request = json.loads(raw)
        if not isinstance(request, dict) or set(request) - {'target'} != {
            'projectId', 'protocolId', 'protocolDbId', 'viewerId'
        } or ('target' in request and not validTarget(request['target'])):
            return 2
        if (any(type(request[k]) is not int or request[k] <= 0 for k in
                ('projectId', 'protocolId', 'protocolDbId'))
                or type(request['viewerId']) is not str or
                len(request['viewerId']) > 255):
            return 2
        result = _evaluate(request)
        wire = json.dumps(result, separators=(',', ':'), ensure_ascii=False,
                          allow_nan=False).encode('utf-8')
        if len(wire) > _MAX_REPLY:
            return 2
        sys.stdout.buffer.write(b'__SCIPION_VIEWER_FORM_JSON__:' + wire + b'\n')
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        # The parent logs the tail of stderr; the reply itself stays generic.
        import traceback
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
