"""How far a project import has gone, kept for the import window."""
import os

from app.backend.api.services import import_progress
from app.backend.api.services.import_progress import ImportProgress, read, treeSize


def test_TheStepsAndWhatIsDoneAreReadBack(tmp_path, monkeypatch):
    monkeypatch.setattr(import_progress, "FOLDER", str(tmp_path / "imports"))
    monkeypatch.setattr(import_progress, "EVERY_SECONDS", 0)
    progress = ImportProgress(3, "abcdef123456")
    progress.step("copying", total=1000, unit="bytes")
    progress.advance(400)
    state = read(3, "abcdef123456")
    assert state["step"] == "copying" and state["done"] == 400 and state["total"] == 1000
    # Another user does not see it; an id that is not one reads nothing
    assert read(4, "abcdef123456") is None and read(3, "../../etc") is None
    progress.finish("it broke")
    assert read(3, "abcdef123456")["step"] == "failed" and read(3, "abcdef123456")["error"] == "it broke"
    # Without an id nothing is written
    ImportProgress(3, None).step("copying")
    assert os.listdir(tmp_path / "imports") == ["3_abcdef123456.json"]


def test_TheSizeOfACopyLeavesLinksAside(tmp_path):
    folder = tmp_path / "project"
    (folder / "Runs").mkdir(parents=True)
    (folder / "Runs" / "a.mrc").write_bytes(b"x" * 100)
    (folder / "project.sqlite").write_bytes(b"y" * 20)
    os.symlink("/data/elsewhere/huge.mrcs", folder / "Runs" / "link.mrcs")
    assert treeSize(str(folder)) == {"bytes": 120, "files": 3}


def test_TheCopyIsCounted(tmp_path, monkeypatch):
    from app.backend.runtime.project_import_service import RuntimeProjectImportService

    monkeypatch.setattr(import_progress, "FOLDER", str(tmp_path / "imports"))
    monkeypatch.setattr(import_progress, "EVERY_SECONDS", 0)
    source = tmp_path / "source"
    (source / "Runs").mkdir(parents=True)
    (source / "Runs" / "a.mrc").write_bytes(b"x" * 300)
    progress = ImportProgress(3, "copycopy1234")
    RuntimeProjectImportService._materializeProject(sourcePath=source, targetPath=tmp_path / "copy",
                                                    progress=progress)
    state = read(3, "copycopy1234")
    assert state["step"] == "copying" and state["total"] == 300 and state["done"] == 300
    assert (tmp_path / "copy" / "Runs" / "a.mrc").exists()


class _Mapper:
    def __init__(self):
        self.deleted = []

    def insertProject(self, **kwargs):
        return 99

    def deleteProject(self, projectId, ownerId):
        self.deleted.append(projectId)
        return True


def _source(tmp_path):
    source = tmp_path / "source"
    (source / "Runs").mkdir(parents=True)
    for number in range(3):
        (source / "Runs" / ("%d.mrc" % number)).write_bytes(b"x" * 10)
    return source


def test_AnImportStoppedWhileCopyingIsUndone(tmp_path, monkeypatch):
    import pytest

    from app.backend.api.services.import_progress import ImportStopped, requestStop
    from app.backend.runtime.project_import_service import RuntimeProjectImportService
    from app.backend.utils import background_delete

    monkeypatch.setattr(import_progress, "FOLDER", str(tmp_path / "imports"))
    monkeypatch.setattr(background_delete, "removeInBackground", lambda path: __import__("shutil").rmtree(path))
    projects = tmp_path / "projects"
    projects.mkdir()
    progress = ImportProgress(3, "stopstop1234")
    # Nothing going on there, or someone else's: nothing to stop
    assert requestStop(3, "nosuchimport1") is False and requestStop(4, "stopstop1234") is False
    assert requestStop(3, "stopstop1234") is True
    mapper = _Mapper()
    with pytest.raises(ImportStopped):
        RuntimeProjectImportService().importProject(
            mapper=mapper, ownerId=3, sourcePath=_source(tmp_path), targetPath=projects / "copy",
            projectsPath=projects, description="", statusValue="", migrateProjectCallback=lambda *a: {},
            progress=progress)
    assert not (projects / "copy").exists() and mapper.deleted == []
    assert (tmp_path / "source" / "Runs" / "0.mrc").exists()
    progress.finish(stopped=True)
    assert read(3, "stopstop1234")["step"] == "stopped"
    assert not os.path.exists(str(tmp_path / "imports" / "3_stopstop1234.json.stop"))
    # Ended: no stop asked any more
    assert requestStop(3, "stopstop1234") is False


def test_AnImportStoppedWhileReadingItsProtocolsIsUndone(tmp_path, monkeypatch):
    import pytest

    from app.backend.api.services.import_progress import ImportStopped
    from app.backend.runtime.project_import_service import RuntimeProjectImportService
    from app.backend.utils import background_delete

    monkeypatch.setattr(background_delete, "removeInBackground", lambda path: __import__("shutil").rmtree(path))
    projects = tmp_path / "projects"
    projects.mkdir()
    mapper = _Mapper()

    def migrate(projectId, projectPath):
        # Reading the protocols wraps it, as the project's own code may
        try:
            raise ImportStopped("The import was stopped")
        except ImportStopped as error:
            raise RuntimeError("Could not read protocol 12") from error

    with pytest.raises(ImportStopped):
        RuntimeProjectImportService().importProject(
            mapper=mapper, ownerId=3, sourcePath=_source(tmp_path), targetPath=projects / "copy",
            projectsPath=projects, description="", statusValue="", migrateProjectCallback=migrate)
    assert mapper.deleted == [99] and not (projects / "copy").exists()
