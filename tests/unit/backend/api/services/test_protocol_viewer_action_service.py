import pytest

from app.backend.api.services import protocol_viewer_action_service as service
from app.backend.api.services.protocol_viewer_dynamic_form_service import (
    DynamicProtocolViewerFormError,
)
from app.backend.api.services.protocol_viewer_file_token_service import (
    readViewerFileToken, readViewerFileTokenPaths,
)

VIEWER = 'xmipp3.viewers.viewer_cl2d.XmippCL2DViewer'


class Mapper:
    def __init__(self, allowed=True):
        self.allowed = allowed

    def getProject(self, projectId, userId):
        return {'id': projectId} if self.allowed else None


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setenv('SCIPION_EXPERIMENTAL_PROTOCOL_VIEWER_EVAL', '1')
    monkeypatch.setattr(service, 'resolvePersistedProtocolViewerCandidates', lambda **kw: {
        'protocolDbId': 9253,
        'viewers': [{'id': VIEWER, 'viewerKind': 'protocol-form'},
                    {'id': 'pwem.viewers.DataViewer', 'viewerKind': 'simple'}],
    })


def reply(**changes):
    payload = {'ok': True, 'status': 'viewer-action', 'projectId': 7,
               'protocolId': '115', 'viewerId': VIEWER, 'action': 'showConvergence',
               'items': [], 'messages': [], 'omittedItems': 0}
    payload.update(changes)
    return payload


def run(worker_reply=None, worker_error=None, mapper=None, **changes):
    calls = []

    def runner(request, timeout):
        calls.append((request, timeout))
        if worker_error:
            raise DynamicProtocolViewerFormError(worker_error)
        return worker_reply if worker_reply is not None else reply()

    kwargs = dict(mapper=mapper or Mapper(), current_user={'id': 1}, project_id=7,
                  protocol_id=115, viewer_id=VIEWER, action='showConvergence',
                  values={'doShowLastLevel': 1}, snapshot={}, worker_runner=runner)
    kwargs.update(changes)
    return service.runProtocolViewerAction(**kwargs), calls


def code_of(**kwargs):
    with pytest.raises(service.ProtocolViewerActionError) as error:
        run(**kwargs)
    return error.value.code


def test_worker_receives_the_authorized_request_and_configured_timeout(monkeypatch):
    monkeypatch.setenv('SCIPION_PROTOCOL_VIEWER_ACTION_TIMEOUT', '300')
    result, calls = run()
    assert calls == [({'projectId': 7, 'protocolId': 115, 'protocolDbId': 9253,
                       'viewerId': VIEWER, 'action': 'showConvergence',
                       'values': {'doShowLastLevel': 1}}, 300)]
    assert result['status'] == 'viewer-action' and result['items'] == []


def test_nothing_runs_without_flag_access_or_an_applicable_viewer(monkeypatch):
    assert code_of(mapper=Mapper(allowed=False)) == 'unauthorized'
    assert code_of(viewer_id='pwem.viewers.DataViewer') == 'viewer_not_applicable'
    assert code_of(action='not valid') == 'invalid_identity'
    assert code_of(values={'x': [1]}) == 'invalid_values'
    monkeypatch.setenv('SCIPION_EXPERIMENTAL_PROTOCOL_VIEWER_EVAL', '0')
    assert code_of() == 'evaluation_disabled'


def test_files_are_returned_with_signed_tokens_and_outputs_as_references():
    items = [
        {'kind': 'data', 'viewClass': 'DataView', 'title': 'level_classes.xmd',
         'format': 'metadata', 'path': 'Runs/000115/extra/level_classes.xmd',
         'table': 'info', 'index': None, 'viewParams': {'mode': 'table'}, 'output': None},
        {'kind': 'data', 'viewClass': 'ObjectView', 'title': 'x', 'format': 'metadata',
         'path': None, 'table': None, 'index': None, 'viewParams': {},
         'output': {'protocolId': 22, 'outputName': 'outputParticles',
                    'className': 'SetOfParticles'}},
        {'kind': 'image', 'title': 'avg', 'path': 'Runs/000115/extra/avg.mrc'},
    ]
    result, _ = run(worker_reply=reply(items=items, injected='never'))
    data, output, image = result['items']
    assert readViewerFileToken(data['fileToken'], 7) == 'Runs/000115/extra/level_classes.xmd'
    assert data['table'] == 'info' and data['viewParams'] == {'mode': 'table'}
    assert output['fileToken'] is None and output['output']['outputName'] == 'outputParticles'
    assert readViewerFileToken(image['fileToken'], 7) == 'Runs/000115/extra/avg.mrc'
    assert 'injected' not in result


def test_volumes_are_signed_together_and_desktop_launches_reported():
    paths = ['Runs/000019_LocSharp/extra/sharpened.mrc', 'Runs/000019_LocSharp/extra/input.mrc']
    result, _ = run(worker_reply=reply(items=[
        {'kind': 'volumes', 'viewClass': 'ChimeraView', 'title': '2 volumes', 'paths': paths,
         'desktopProgram': 'ChimeraX'},
        {'kind': 'desktop', 'viewClass': 'VmdView', 'program': 'vmd'},
    ]))
    volumes, desktop = result['items']
    assert readViewerFileTokenPaths(volumes['fileToken'], 7) == paths
    assert volumes['desktopProgram'] == 'ChimeraX'
    assert desktop == {'kind': 'desktop', 'viewClass': 'VmdView', 'program': 'vmd'}
    assert code_of(worker_reply=reply(items=[{'kind': 'volumes', 'paths': ['/etc/passwd']}])) == 'invalid_worker_reply'


def test_links_are_forwarded_only_for_web_addresses():
    url = 'https://cryosparc.example.org/browse/P12-W3-J45'
    result, _ = run(worker_reply=reply(items=[{'kind': 'link', 'url': url, 'title': url}]))
    assert result['items'] == [{'kind': 'link', 'url': url, 'title': url}]


@pytest.mark.parametrize('item', [
    {'kind': 'link', 'url': 'javascript:alert(1)'},
    {'kind': 'link', 'url': 'file:///etc/passwd'},
    {'kind': 'image', 'title': 'x', 'path': '/etc/passwd'},
    {'kind': 'data', 'path': '../x.xmd', 'output': None},
    {'kind': 'data', 'path': None, 'output': None},
    {'kind': 'plot', 'mediaType': 'text/html', 'data': '<script>'},
    {'kind': 'launch', 'command': 'rm'},
])
def test_unsafe_or_unknown_items_reject_the_reply(item):
    assert code_of(worker_reply=reply(items=[item])) == 'invalid_worker_reply'


def test_worker_errors_keep_their_code_and_messages():
    with pytest.raises(service.ProtocolViewerActionError) as error:
        run(worker_reply=reply(ok=False, error='validation_failed',
                               messages=['Select a level']))
    assert (error.value.code, error.value.messages) == ('validation_failed', ['Select a level'])
    assert code_of(worker_reply=reply(ok=False, error='anything')) == 'invalid_worker_reply'
    assert code_of(worker_reply=reply(action='other')) == 'worker_identity_mismatch'
    assert code_of(worker_error='worker_timeout') == 'worker_timeout'


def test_timeout_setting_is_bounded(monkeypatch):
    for raw, expected in (('', 120), ('x', 120), ('1', 5), ('99999', 1800), ('600', 600)):
        monkeypatch.setenv('SCIPION_PROTOCOL_VIEWER_ACTION_TIMEOUT', raw)
        assert service.actionTimeoutSeconds() == expected


from pyworkflow.viewer import ProtocolViewer as _ProtocolViewer


class AtomStructFormViewer(_ProtocolViewer):
    """Stands for an installed viewer with a form whose target is an object, not a protocol."""
    _targets = []


def _objectViewerSnapshot():
    from app.backend.api.services.protocol_viewer_inventory_service import _class_identity
    return {'viewers': {'AtomStructFormViewer': AtomStructFormViewer}}, _class_identity(AtomStructFormViewer)


def test_a_viewer_of_an_output_runs_on_that_output():
    snapshot, viewerId = _objectViewerSnapshot()
    target = {'outputName': 'outputAtomStructs', 'itemId': 4}
    worker_reply = reply(viewerId=viewerId, action='displaySoftware')
    result, calls = run(worker_reply=worker_reply, snapshot=snapshot, viewer_id=viewerId,
                        action='displaySoftware', values={'displaySoftware': 0}, target=target)
    assert calls[0][0]['target'] == target
    assert 'desktop' not in calls[0][0]
    assert result['items'] == []


def test_a_viewer_of_an_output_must_be_an_installed_form_viewer():
    snapshot, _ = _objectViewerSnapshot()
    target = {'outputName': 'outputAtomStructs', 'itemId': None}
    assert code_of(snapshot=snapshot, viewer_id='pwem.viewers.NotInstalled', target=target) == 'viewer_not_applicable'
    assert code_of(snapshot=snapshot, viewer_id=VIEWER, target={'outputName': 'bad name'}) == 'viewer_not_applicable'


def test_programs_open_in_a_browser_window_when_the_browser_is_elsewhere(monkeypatch):
    from app.backend.api.services import remote_display_service as displays
    started = []
    monkeypatch.setattr(displays, 'startSession', lambda **kwargs: started.append(kwargs) or {
        'id': 'abc', 'title': kwargs['title'], 'projectId': 7, 'createdAt': 1.0, 'password': 'secret'})
    program = {'kind': 'unsupported', 'viewClass': 'PyMolView', 'reason': 'desktop_command', 'detail': ''}
    plot = {'kind': 'unsupported', 'viewClass': 'Other', 'reason': 'unknown_view', 'detail': ''}
    result, calls = run(worker_reply=reply(items=[program, plot]), desktop=False)

    assert calls[0][0]['desktop'] is False
    command = started[0]['command']
    assert command[1:3] == ['-m', 'app.backend.api.services.remote_viewer_action_worker']
    # The action runs again on that display, as authorized: the same request, its screen given there
    import json
    assert 'desktop' not in json.loads(command[3]) and json.loads(command[3])['action'] == 'showConvergence'
    assert result['display']['id'] == 'abc'
    assert [item['viewClass'] for item in result['items']] == ['Other']


def test_a_browser_on_this_computer_gets_no_window():
    program = {'kind': 'unsupported', 'viewClass': 'PyMolView', 'reason': 'desktop_command', 'detail': ''}
    result, calls = run(worker_reply=reply(items=[program]))
    assert 'display' not in result and 'desktop' not in calls[0][0]
