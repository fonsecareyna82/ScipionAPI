"""Capture and translation of the Views produced by ProtocolViewer actions."""
import base64

import pytest

from app.backend.api.services import protocol_viewer_action_worker as worker


class FakeProject:
    port = None

    def __init__(self, path):
        self._path = str(path)

    def getPath(self):
        return self._path


class FakeOutputs:
    def __init__(self, known=None):
        self.known = known or {}

    def find(self, object_id):
        return self.known.get(str(object_id))


@pytest.fixture
def project(tmp_path):
    (tmp_path / 'Runs' / '000115_CL2D' / 'extra').mkdir(parents=True)
    (tmp_path / 'Runs' / '000115_CL2D' / 'extra' / 'level_classes.xmd').write_text('data_info\n')
    (tmp_path / 'Runs' / '000115_CL2D' / 'extra' / 'hierarchy.txt').write_text('class 1 -> 2\n')
    (tmp_path / 'Runs' / '000115_CL2D' / 'extra' / 'avg.mrc').write_bytes(b'\0' * 16)
    return tmp_path


def translate(view, project, outputs=None):
    return worker.translateView(view, worker.PathResolver(str(project)),
                                outputs or FakeOutputs())


def test_data_view_block_becomes_a_project_file_with_table(project):
    from pwem.viewers.views import DataView
    item = translate(DataView('info@Runs/000115_CL2D/extra/level_classes.xmd'), project)
    assert item['kind'] == 'data'
    assert item['format'] == 'metadata'
    assert item['table'] == 'info'
    assert item['path'] == 'Runs/000115_CL2D/extra/level_classes.xmd'
    assert item['output'] is None


def test_indexed_image_path_keeps_the_index(project):
    from pwem.viewers.views import DataView
    item = translate(DataView('3@Runs/000115_CL2D/extra/avg.mrc'), project)
    assert (item['format'], item['index'], item['path']) == (
        'image', 3, 'Runs/000115_CL2D/extra/avg.mrc')


def test_object_view_of_a_stored_output_points_to_the_output(project):
    from pwem.viewers.views import ObjectView
    output = {'protocolId': 22, 'outputName': 'outputParticles', 'className': 'SetOfParticles'}
    view = ObjectView(FakeProject(project), '1003860', '/tmp/elsewhere/particles.sqlite',
                      viewParams={'mode': 'gallery', 'unknown': 'dropped'})
    item = translate(view, project, FakeOutputs({'1003860': output}))
    assert item['output'] == output
    assert item['path'] is None
    assert item['viewParams'] == {'mode': 'gallery'}


def test_files_outside_the_project_are_not_exposed(project, tmp_path_factory):
    from pwem.viewers.views import DataView, ImageView
    outside = tmp_path_factory.mktemp('outside') / 'x.xmd'
    outside.write_text('data_x\n')
    assert translate(DataView(str(outside)), project)['reason'] == 'file_outside_project'
    assert translate(ImageView(str(outside)), project)['kind'] == 'unsupported'


def test_text_message_and_command_views(project, monkeypatch):
    import shutil
    from pyworkflow.viewer import CommandView, MessageView, TextView, MSG_WARN
    monkeypatch.setattr(shutil, 'which', lambda program, path=None: '/usr/bin/' + program)
    text = translate(TextView([str(project / 'Runs/000115_CL2D/extra/hierarchy.txt'),
                               'Runs/missing.txt']), project)
    assert text['files'][0]['content'] == 'class 1 -> 2\n'
    assert text['files'][1]['missing'] is True
    message = translate(MessageView('No classes', 'Info', MSG_WARN), project)
    assert (message['kind'], message['level'], message['text']) == ('message', 'warning', 'No classes')
    command = translate(CommandView('chimera x.cxc'), project)
    assert (command['kind'], command['reason']) == ('unsupported', 'desktop_command')
    assert 'x.cxc' not in str(command)


def test_unknown_views_are_reported_by_class_name(project):
    from pyworkflow.viewer import View

    class PluginOnlyView(View):
        pass

    item = translate(PluginOnlyView(), project)
    assert item == {'kind': 'unsupported', 'viewClass': 'PluginOnlyView',
                    'reason': 'unknown_view'}


def test_shown_plotters_tables_and_pyplot_figures_are_captured_and_restored(project):
    from pyworkflow.gui.plotter import Plotter
    from pyworkflow.viewer import TextView
    import pwem.viewers.views as views
    import matplotlib.pyplot as plt

    original_show = TextView.show
    original_table_init = views.TableView.__init__
    collector = worker.ViewCollector()
    with worker.captureShownViews(collector):
        plotter = Plotter(mainTitle='Convergence')
        plotter.createSubPlot('Similarity', 'iteration', 'value').plot([1, 2], [3, 4])
        plotter.show()
        views.TableView(['class', 'size'], [(1, 10), (2, 20)], title='Sizes')
        figure = plt.figure()
        figure.add_subplot(111).plot([0, 1])
        plt.show()
    assert TextView.show is original_show
    assert views.TableView.__init__ is original_table_init

    items = [translate(view, project) for view in collector.views]
    plot = items[0]
    assert plot['kind'] == 'plot' and plot['title'] == 'Convergence'
    assert base64.b64decode(plot['data'])[:8] == b'\x89PNG\r\n\x1a\n'
    assert items[1] == {'kind': 'table', 'title': 'Sizes', 'message': '',
                        'header': ['class', 'size'], 'rows': [[1, 10], [2, 20]],
                        'truncated': False}
    assert [item['kind'] for item in items[2:]] == ['plot'] * (len(items) - 2)
    plt.close('all')


def test_curves_given_to_the_fsc_viewer_go_to_the_web_fsc_viewer(project):
    import matplotlib.pyplot as plt
    from pwem.objects import FSC
    from pwem.viewers.viewer_fsc import FscViewer

    original_visualize = FscViewer.visualize
    gold = FSC(objLabel='iter 25')
    gold.setData([0.0, 0.1, 0.2, 0.3], [1.0, 0.8, 0.1, 0.0])
    broken = FSC(objLabel='nan curve')
    broken.setData([0.1, 0.2], ['nan', 'nan'])

    class Protocol:
        def getRunName(self):
            return 'refine'

    collector = worker.ViewCollector()
    with worker.captureShownViews(collector):
        viewer = FscViewer(project=FakeProject(project), protocol=Protocol(),
                           threshold=0.5, figure=None, addButton=True)
        viewer.visualize([gold, broken])
        plt.show()
    assert FscViewer.visualize is original_visualize

    items = [translate(view, project) for view in collector.views]
    assert len(items) == 1, 'the viewer figure is not shown as a plot too'
    assert items[0]['kind'] == 'fsc'
    assert items[0]['threshold'] == 0.5
    assert items[0]['truncated'] is False
    (row,) = items[0]['rows']
    assert row['label'] == 'iter 25'
    assert row['x'] == [0.0, 0.1, 0.2, 0.3] and row['y'] == [1.0, 0.8, 0.1, 0.0]
    assert row['resolution'] > 0
    plt.close('all')


@pytest.mark.parametrize('field, value, expected', [
    ({'control': 'select', 'choices': ['last', 'selection']}, 1, 1),
    ({'control': 'select', 'choices': ['last', 'selection']}, 'selection', 1),
    ({'control': 'select', 'choices': ['last', 'selection']}, '0', 0),
    ({'control': 'boolean'}, 'true', True),
    ({'control': 'integer'}, ' 12 ', 12),
    ({'control': 'number'}, '0.5', 0.5),
    ({'control': 'numeric-range'}, '1-3,5', '1-3,5'),
])
def test_form_values_are_coerced_to_the_param_type(field, value, expected):
    assert worker._coerce_value(dict(field, label='Field'), value) == expected


@pytest.mark.parametrize('field, value', [
    ({'control': 'select', 'choices': ['last']}, 3),
    ({'control': 'boolean'}, 1),
    ({'control': 'integer'}, '1.5'),
    ({'control': 'number'}, 'nan?'),
    ({'control': 'text'}, True),
])
def test_invalid_form_values_are_rejected(field, value):
    with pytest.raises(worker.ViewerActionError) as error:
        worker._coerce_value(dict(field, label='Field'), value)
    assert error.value.code == 'invalid_values'


class FakeAttribute:
    def __init__(self, value=None):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class FakeViewer:
    def __init__(self, handlers, errors=()):
        self.handlers = handlers
        self.errors = list(errors)
        self.level = FakeAttribute(0)

    def _getVisualizeDict(self):
        return self.handlers

    def validate(self):
        return self.errors


class FakeContext:
    def __init__(self, viewer, project):
        self.viewer = viewer
        self.project = FakeProject(project)
        self.protocol = None


@pytest.fixture
def fields(monkeypatch):
    monkeypatch.setattr(worker, 'editableViewerFields', lambda context: {
        'level': {'name': 'level', 'label': 'Level', 'control': 'select',
                  'choices': ['last', 'selection']},
    })
    monkeypatch.setattr(worker, 'OutputIndex', lambda *args: FakeOutputs())


def test_action_applies_values_and_collects_shown_and_returned_views(project, fields):
    from pyworkflow.viewer import MessageView
    from pwem.viewers.views import DataView

    def handler(name):
        assert viewer.level.get() == 1
        MessageView('shown by the handler').show()
        viewer.showError('Nothing selected')
        return [DataView('info@Runs/000115_CL2D/extra/level_classes.xmd')]

    viewer = FakeViewer({'showConvergence': handler})
    result = worker.runViewerAction(FakeContext(viewer, project), 'showConvergence',
                                    {'level': 'selection', 'unknown': 5})
    assert [item['kind'] for item in result['items']] == ['message', 'data']
    assert result['messages'] == [{'level': 'error', 'title': '', 'text': 'Nothing selected'}]


def test_unknown_action_validation_errors_and_handler_failures(project, fields):
    def broken(name):
        raise RuntimeError('missing level file')

    viewer = FakeViewer({'show': broken})
    with pytest.raises(worker.ViewerActionError) as error:
        worker.runViewerAction(FakeContext(viewer, project), 'other', {})
    assert error.value.code == 'unknown_action'
    with pytest.raises(worker.ViewerActionError) as error:
        worker.runViewerAction(FakeContext(viewer, project), 'show', {})
    assert (error.value.code, error.value.messages) == ('action_failed', ['missing level file'])
    viewer.errors = ['Select at least one level']
    with pytest.raises(worker.ViewerActionError) as error:
        worker.runViewerAction(FakeContext(viewer, project), 'show', {})
    assert (error.value.code, error.value.messages) == (
        'validation_failed', ['Select at least one level'])


def test_worker_request_shape_is_strict():
    request = {'projectId': 7, 'protocolId': 115, 'protocolDbId': 9253,
               'viewerId': 'xmipp3.viewers.viewer_cl2d.XmippCL2DViewer',
               'action': 'classesToShow', 'values': {}}
    assert worker._valid_request(request)
    for change in ({'action': 'not an action'}, {'values': []}, {'projectId': 0},
                   {'extra': 1}):
        assert not worker._valid_request(dict(request, **change))


def test_pages_opened_in_the_desktop_browser_become_links(project):
    import webbrowser
    original = webbrowser.open_new_tab
    collector = worker.ViewCollector()
    with worker.captureShownViews(collector):
        assert webbrowser.open_new_tab("http://cryosparc.local:39000/browse/P12-W3-J45") is True
        webbrowser.open("javascript:alert(1)")
    assert webbrowser.open_new_tab is original
    items = [translate(view, project) for view in collector.views]
    assert items[0] == {"kind": "link", "url": "http://cryosparc.local:39000/browse/P12-W3-J45",
                        "title": "http://cryosparc.local:39000/browse/P12-W3-J45"}
    assert items[1]["kind"] == "unsupported" and items[1]["reason"] == "invalid_link"


@pytest.fixture
def chimera_project(project):
    extra = project / 'Runs' / '000115_CL2D' / 'extra'
    (extra / 'volume.mrc').write_bytes(b'\0' * 16)
    (extra / 'half1.map').write_bytes(b'\0' * 16)
    (extra / 'model.pdb').write_text('ATOM\n')
    (extra / 'chimera.cxc').write_text(
        'open %s\nopen half1.map\nopen model.pdb\nvolume #1 level 0.1\n' % (extra / 'volume.mrc'))
    return project


def chimera_view(command):
    from pyworkflow.viewer import CommandView

    class ChimeraView(CommandView):
        pass

    return ChimeraView(command)


def test_chimerax_volumes_from_files_and_scripts_go_to_the_volume_viewer(chimera_project):
    view = chimera_view('/opt/chimerax/bin/ChimeraX "Runs/000115_CL2D/extra/chimera.cxc" &')
    item = translate(view, chimera_project)
    assert item == {
        'kind': 'volumes', 'viewClass': 'ChimeraView', 'title': '2 volumes',
        'paths': ['Runs/000115_CL2D/extra/volume.mrc', 'Runs/000115_CL2D/extra/half1.map'],
        'desktopProgram': None,
    }


def test_chimerax_opens_on_the_server_screen_when_it_has_one(chimera_project, monkeypatch):
    import shutil
    import subprocess
    monkeypatch.setattr(shutil, 'which', lambda program, path=None: program)
    launched = []
    monkeypatch.setattr(subprocess, 'Popen', lambda command, **kwargs: launched.append((command, kwargs)))
    view = chimera_view('/opt/chimerax/bin/ChimeraX "Runs/000115_CL2D/extra/volume.mrc:mrc" &')
    item = worker.translateView(view, worker.PathResolver(str(chimera_project)), FakeOutputs(),
                                {'DISPLAY': ':1'})
    assert item['desktopProgram'] == 'ChimeraX'
    assert item['paths'] == ['Runs/000115_CL2D/extra/volume.mrc']
    command, kwargs = launched[0]
    assert command.startswith('/opt/chimerax/bin/ChimeraX')
    assert kwargs['env']['DISPLAY'] == ':1' and kwargs['start_new_session'] is True


def test_programs_opened_on_the_screen_show_their_windows(chimera_project, monkeypatch):
    import shutil
    import subprocess
    monkeypatch.setattr(shutil, 'which', lambda program, path=None: program)
    for name, value in (('QT_QPA_PLATFORM', 'offscreen'), ('MPLBACKEND', 'Agg'), ('SCIPION_VIEWER_FORM_CHILD', '1')):
        monkeypatch.setenv(name, value)
    launched = []
    monkeypatch.setattr(subprocess, 'Popen', lambda command, **kwargs: launched.append(kwargs['env']))
    view = chimera_view('/opt/pymol/bin/pymol Runs/000219_ProtImportPdb/extra/5ni1.cif')
    view._env = None
    worker.translateView(view, worker.PathResolver(str(chimera_project)), FakeOutputs(),
                         {'DISPLAY': ':1'})
    env = launched[0]
    assert env['DISPLAY'] == ':1'
    assert not {'QT_QPA_PLATFORM', 'MPLBACKEND', 'SCIPION_VIEWER_FORM_CHILD'} & set(env)


def test_programs_without_volumes_are_launched_or_reported(chimera_project, monkeypatch):
    import shutil
    import subprocess
    monkeypatch.setattr(shutil, 'which', lambda program, path=None: program)
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: None)
    view = chimera_view('/opt/chimerax/bin/ChimeraX "Runs/000115_CL2D/extra/model.pdb" &')
    resolver = worker.PathResolver(str(chimera_project))
    assert worker.translateView(view, resolver, FakeOutputs(), {'DISPLAY': ':1'}) == {
        'kind': 'desktop', 'viewClass': 'ChimeraView', 'program': 'ChimeraX'}
    reported = worker.translateView(view, resolver, FakeOutputs())
    assert (reported['reason'], reported['detail']) == ('desktop_command', '1 atomic model file(s)')


def test_a_program_that_is_not_installed_is_not_launched(chimera_project, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: pytest.fail('launched'))
    view = chimera_view('/not/installed/ChimeraX "Runs/000115_CL2D/extra/volume.mrc" &')
    item = worker.translateView(view, worker.PathResolver(str(chimera_project)), FakeOutputs(),
                                {'DISPLAY': ':1'})
    assert item['kind'] == 'volumes' and item['desktopProgram'] is None


class FakeRuntimeSet:
    """A Set of the web runtime: asked for its file, it answers what the runtime answers."""

    def __init__(self, obj_id, folder):
        self.obj_id = obj_id
        self.folder = folder
        self.written = 0

    def getObjId(self):
        return self.obj_id

    def getFileName(self):
        from app.backend.runtime.set_file_references import referenceFor
        return referenceFor(self) or self.writeFileCopy()

    def writeFileCopy(self):
        import sqlite3
        self.written += 1
        path = str(self.folder / 'copy.sqlite')
        sqlite3.connect(path).close()
        return path


def test_a_view_of_a_sets_file_shows_that_set_without_writing_a_copy(project, fields, monkeypatch,
                                                                     tmp_path_factory):
    from pwem.viewers.views import ObjectView
    output = {'protocolId': 40, 'outputName': 'outputClasses', 'className': 'SetOfClasses2D'}
    monkeypatch.setattr(worker, 'OutputIndex', lambda *args: FakeOutputs({'12': output}))
    classes = FakeRuntimeSet(12, tmp_path_factory.mktemp('copies'))

    # As relion, eman2 or cryoSPARC viewers do: the View's inputid is the protocol's
    viewer = FakeViewer({'showClasses': lambda name: [
        ObjectView(FakeProject(project), '40', classes.getFileName())]})
    result = worker.runViewerAction(FakeContext(viewer, project), 'showClasses', {})

    item = result['items'][0]
    assert (item['kind'], item['output'], item['title']) == ('data', output, 'outputClasses')
    assert classes.written == 0


def test_a_viewer_that_reads_a_sets_file_gets_the_real_file(project, fields, monkeypatch, tmp_path_factory):
    from pyworkflow.mapper.sqlite_db import SqliteDb
    monkeypatch.setattr(worker, 'OutputIndex', lambda *args: FakeOutputs())
    particles = FakeRuntimeSet(12, tmp_path_factory.mktemp('copies'))
    opened = []

    def plot(name):
        db = SqliteDb()
        db._createConnection(particles.getFileName(), 1)
        opened.append(db._dbName)
        db.connection.close()
        return []

    worker.runViewerAction(FakeContext(FakeViewer({'plot': plot}), project), 'plot', {})
    assert opened == [str(particles.folder / 'copy.sqlite')]
    assert particles.written == 1


def test_a_command_given_as_a_list_is_launched_as_its_line(chimera_project, monkeypatch):
    """PyMol's view gives its command as a list: it opens as ChimeraX's string ones do."""
    import shutil
    import subprocess
    from pyworkflow.viewer import CommandView
    launched = []
    monkeypatch.setattr(shutil, 'which', lambda program, path=None: program)
    monkeypatch.setattr(subprocess, 'Popen', lambda command, **kwargs: launched.append(command))

    class PyMolView(CommandView):
        pass

    view = PyMolView(['/envs/openbabel/bin/pymol', str(chimera_project / 'Runs/000115_CL2D/extra/model.pdb')])
    resolver = worker.PathResolver(str(chimera_project))
    assert worker.translateView(view, resolver, FakeOutputs(), {'DISPLAY': ':1'})['kind'] == 'desktop'
    assert launched[0].startswith('/envs/openbabel/bin/pymol ')
    reported = worker.translateView(PyMolView(['/envs/openbabel/bin/pymol', 'Runs/000115_CL2D/extra/model.pdb']),
                                    resolver, FakeOutputs())
    assert (reported['reason'], reported['detail']) == ('desktop_command', '1 atomic model file(s)')


def test_worker_requests_may_name_an_output_and_keep_programs_off_this_screen():
    request = {'projectId': 7, 'protocolId': 219, 'protocolDbId': 9253,
               'viewerId': 'pwchem.viewers.viewers_data.AtomStructViewer',
               'action': 'displaySoftware', 'values': {}}
    assert worker._valid_request(dict(request, target={'outputName': 'outputPdb', 'itemId': None}, desktop=False))
    assert worker._valid_request(dict(request, target={'outputName': 'outputAtomStructs', 'itemId': 4}))
    for change in ({'target': {'outputName': 'not a name'}}, {'target': {'outputName': 'out', 'itemId': '4'}},
                   {'target': {'outputName': 'out', 'other': 1}}, {'desktop': 'no'}):
        assert not worker._valid_request(dict(request, **change))


def test_the_output_a_viewer_of_objects_shows():
    from app.backend.api.services.protocol_viewer_dynamic_form_worker import targetObject

    class Item:
        def __init__(self, objId):
            self.objId = objId

        def getObjId(self):
            return self.objId

        def clone(self):
            return Item(self.objId)

    class Models(list):
        def iterItems(self):
            return iter(self)

    class Protocol:
        outputAtomStructs = Models([Item(4), Item(7)])
        outputPdb = Item(1)

    assert targetObject(Protocol(), {'outputName': 'outputAtomStructs', 'itemId': 7}).getObjId() == 7
    assert targetObject(Protocol(), {'outputName': 'outputAtomStructs', 'itemId': None}) is Protocol.outputAtomStructs
    # A single object is the one shown, whatever item the page names
    assert targetObject(Protocol(), {'outputName': 'outputPdb', 'itemId': 1}) is Protocol.outputPdb
    for target in ({'outputName': 'outputAtomStructs', 'itemId': 9}, {'outputName': 'missing', 'itemId': None}):
        with pytest.raises(ValueError):
            targetObject(Protocol(), target)


def test_a_program_that_is_not_installed_is_named(chimera_project, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: pytest.fail('launched'))
    view = chimera_view('/nowhere/aliview/aliview Runs/000005_ProtImportSequence/extra/seq.fasta')
    view._env = None
    for display in ({'DISPLAY': ':1'}, {}):
        item = worker.translateView(view, worker.PathResolver(str(chimera_project)), FakeOutputs(), display)
        assert (item['kind'], item['reason'], item['detail']) == ('unsupported', 'program_missing', 'aliview')


def test_a_set_of_the_web_is_shown_as_its_plugin_class(tmp_path):
    """Viewers that check type(obj) == SetOfX get the plugin's own class, read from the Set's file."""
    from pwem.objects import SetOfMicrographs, Micrograph
    from app.backend.api.services.protocol_viewer_dynamic_form_worker import targetObject

    copy = str(tmp_path / 'micrographs.sqlite')
    native = SetOfMicrographs(filename=copy)
    native.setSamplingRate(1.5)
    for index in range(3):
        native.append(Micrograph(location='mic%d.mrc' % index))
    native.write()
    native.close()

    class WebSetOfMicrographs(SetOfMicrographs):
        _postgresqlNativeSetClass = SetOfMicrographs

        def writeFileCopy(self):
            return copy

    web = WebSetOfMicrographs()
    web.setObjId(42)
    web.setObjLabel('outputMicrographs')

    class Protocol:
        outputMicrographs = web

    shown = targetObject(Protocol(), {'outputName': 'outputMicrographs', 'itemId': None})
    assert type(shown) == SetOfMicrographs
    assert (shown.getObjId(), shown.getObjLabel(), shown.getSize(), shown.getSamplingRate()) == (
        42, 'outputMicrographs', 3, 1.5)



def test_programs_a_viewer_starts_by_itself_are_told_to_the_web(monkeypatch, tmp_path):
    """e.g. an interactive diagram the viewer opens in a window of its own instead of returning a View."""
    import os
    import signal
    import subprocess
    from app.backend.api.services import protocol_viewer_action_worker as aw

    monkeypatch.setenv('MPLBACKEND', 'Agg')
    monkeypatch.setattr(aw, 'PROGRAM_START_SECONDS', 1.0)
    envFile = tmp_path / 'env.txt'
    collector = aw.ViewCollector()
    with aw.captureStartedPrograms({'DISPLAY': ':7'}) as started:
        window = subprocess.Popen('env > %s; exec sleep 30' % envFile, shell=True)
        subprocess.Popen("conda_activate=x && python drawBroken.py 'p'; echo 'No module named rdkit' >&2; exit 3",
                         shell=True)
        subprocess.check_call(['true'])
    try:
        items = aw.describeStartedPrograms(started, collector, onScreen=True)
        assert items == [{'kind': 'desktop', 'viewClass': 'program', 'program': 'env'}]
        [message] = collector.messages
        assert message['level'] == 'error' and 'No module named rdkit' in message['text']
        assert message['title'] == 'drawBroken.py could not be opened'
        environment = envFile.read_text()
        assert 'DISPLAY=:7' in environment and 'MPLBACKEND' not in environment
        assert subprocess.Popen is not started[0].__class__
    finally:
        os.killpg(window.pid, signal.SIGTERM)


def test_without_a_screen_a_started_window_opens_where_the_browser_shows_it(monkeypatch):
    import subprocess
    from app.backend.api.services import protocol_viewer_action_worker as aw

    monkeypatch.setattr(aw, 'PROGRAM_START_SECONDS', 0.5)
    with aw.captureStartedPrograms({}) as started:
        window = subprocess.Popen('exec sleep 30', shell=True)
    items = aw.describeStartedPrograms(started, aw.ViewCollector(), onScreen=False)
    assert [(item['kind'], item['reason']) for item in items] == [('unsupported', 'desktop_command')]
    assert window.wait(timeout=5) is not None


def test_started_program_names():
    from app.backend.api.services.protocol_viewer_action_worker import startedProgramName
    assert startedProgramName('eval "$(conda shell.bash hook)" && conda activate rdkit &&  python '
                              '/x/scripts/drawInteractions.py /runs/p.txt') == 'drawInteractions.py'
    assert startedProgramName(['/usr/bin/pymol', 'a.pse']) == 'pymol'
    assert startedProgramName('CUDA_VISIBLE_DEVICES=0 python run.py') == 'run.py'
