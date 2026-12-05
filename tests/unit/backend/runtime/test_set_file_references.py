"""While a viewer runs, a runtime Set asked for its file answers with a reference and writes no copy; the copy is
written only when something really opens that file or puts it on a command line."""
import sqlite3

from pyworkflow.mapper.sqlite_db import SqliteDb

from app.backend.runtime.postgresql_runtime_set_factory import PostgresqlRuntimeSetMixin
from app.backend.runtime.set_file_references import (
    referencedObjectId, resolveReferencesIn, setFileReferences,
)


class FakeMaterializer:
    def __init__(self, folder):
        self.folder = folder
        self.written = []

    def materialize(self, runtimeSet):
        path = str(self.folder / ("copy-%d.sqlite" % runtimeSet.getObjId()))
        sqlite3.connect(path).close()
        self.written.append(runtimeSet.getObjId())
        return path


class FakeRuntimeSet(PostgresqlRuntimeSetMixin):
    def __init__(self, objId, materializer):
        self._objId = objId
        self._postgresqlSqliteMaterializer = materializer

    def getObjId(self):
        return self._objId


def _writeFile(runtimeSet):
    return runtimeSet.writeFileCopy()


def test_outside_a_viewer_the_file_is_written_as_always(tmp_path):
    materializer = FakeMaterializer(tmp_path)
    runtimeSet = FakeRuntimeSet(12, materializer)

    assert runtimeSet.getFileName() == str(tmp_path / "copy-12.sqlite")
    assert materializer.written == [12]


def test_in_a_viewer_the_file_is_a_reference_and_nothing_is_written(tmp_path):
    materializer = FakeMaterializer(tmp_path)
    runtimeSet = FakeRuntimeSet(12, materializer)

    with setFileReferences(_writeFile):
        fileName = runtimeSet.getFileName()

    assert fileName == "set-reference-12.sqlite"
    assert referencedObjectId(fileName) == 12 and referencedObjectId("/a/set-reference-12.sqlite") == 12
    assert referencedObjectId("/a/particles.sqlite") is None
    assert materializer.written == []
    # Off again after the viewer
    assert runtimeSet.getFileName() == str(tmp_path / "copy-12.sqlite")


def test_opening_the_reference_opens_the_real_file_written_then(tmp_path):
    materializer = FakeMaterializer(tmp_path)
    runtimeSet = FakeRuntimeSet(12, materializer)
    createConnection = SqliteDb._createConnection

    with setFileReferences(_writeFile):
        db = SqliteDb()
        db._createConnection(runtimeSet.getFileName(), 1)
        db.connection.close()

    assert db._dbName == str(tmp_path / "copy-12.sqlite")
    assert materializer.written == [12]
    assert SqliteDb._createConnection is createConnection


def test_a_command_line_gets_the_real_file_wherever_the_reference_was_put(tmp_path):
    materializer = FakeMaterializer(tmp_path)
    runtimeSet = FakeRuntimeSet(12, materializer)
    other = FakeRuntimeSet(30, materializer)

    with setFileReferences(_writeFile):
        reference = runtimeSet.getFileName()
        other.getFileName()  # asked for but not used: never written
        command = resolveReferencesIn("showj -i /project/%s --mode 'set-reference-99.sqlite'" % reference)

    assert command == "showj -i %s --mode 'set-reference-99.sqlite'" % (tmp_path / "copy-12.sqlite")
    assert materializer.written == [12]
