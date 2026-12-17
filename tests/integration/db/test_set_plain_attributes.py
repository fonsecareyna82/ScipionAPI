"""Set attributes named without a leading underscore (e.g. the protein file of a
set of small molecules) are stored, read back and given to viewers."""
import sqlite3

from pwem import objects as emobj
from pyworkflow.object import Boolean, String

from tests.integration.db import test_stored_set_copies as copies
from tests.integration.db.test_stored_set_copies import copyContext  # noqa: F401 (fixture)


class PlainMolecule(emobj.EMObject):
    def __init__(self, **kwargs):
        emobj.EMObject.__init__(self, **kwargs)
        self.poseFile = String(kwargs.get('poseFile'))


class SetOfPlainMolecules(emobj.EMSet):
    ITEM_TYPE = PlainMolecule

    def __init__(self, **kwargs):
        emobj.EMSet.__init__(self, **kwargs)
        self.proteinFile = String()
        self._docked = Boolean(False)


def test_ThePluginAttributeSetAfterCreationReachesTheViewerCopy(copyContext, monkeypatch):
    monkeypatch.setitem(copies.CLASSES, 'PlainMolecule', PlainMolecule)
    monkeypatch.setitem(copies.CLASSES, 'SetOfPlainMolecules', SetOfPlainMolecules)
    molecules, info = copyContext["reserve"](SetOfPlainMolecules())
    # As Extract ligands does: properties set on the Set the protocol works on
    molecules.proteinFile.set('Runs/000366_ProtExtractLigands/1eg2.pdb')
    molecules._docked.set(True)
    molecules.append(PlainMolecule(poseFile='Runs/000366_ProtExtractLigands/lig.cif'))
    stored = copyContext["finalize"](molecules, info)

    assert stored._docked.get() is True
    assert stored.proteinFile.get() == 'Runs/000366_ProtExtractLigands/1eg2.pdb'
    with sqlite3.connect(stored.writeFileCopy()) as copy:
        properties = dict(copy.execute('SELECT key, value FROM Properties'))
    assert properties['proteinFile'] == 'Runs/000366_ProtExtractLigands/1eg2.pdb'


def test_ThePluginAttributeSetBeforeTheOutputIsReservedIsStored(copyContext, monkeypatch):
    monkeypatch.setitem(copies.CLASSES, 'PlainMolecule', PlainMolecule)
    monkeypatch.setitem(copies.CLASSES, 'SetOfPlainMolecules', SetOfPlainMolecules)
    native = SetOfPlainMolecules()
    native.proteinFile.set('Runs/000366_ProtExtractLigands/1eg2.pdb')
    native._docked.set(True)
    molecules, info = copyContext["reserve"](native)
    molecules.append(PlainMolecule(poseFile='Runs/000366_ProtExtractLigands/lig.cif'))
    stored = copyContext["finalize"](molecules, info)
    assert stored._docked.get() is True
    assert stored.proteinFile.get() == 'Runs/000366_ProtExtractLigands/1eg2.pdb'
