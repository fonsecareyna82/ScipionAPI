"""The next protocol prepared from the chat: its input linked, the values asked set, saved and not launched."""
import pytest

from app.backend.api.services import assistant_prepare
from app.backend.api.services.assistant_actions import ProposalError

HELP = {"className": "ProtRefine", "label": "3D refine", "params": [
    {"name": "runName", "label": "Run name", "pointer": False, "default": ""},
    {"name": "inputParticles", "label": "Input particles", "pointer": True, "pointerClass": "SetOfParticles",
     "multiple": False},
    {"name": "referenceVolume", "label": "Reference", "pointer": True, "pointerClass": "Volume, SetOfVolumes",
     "multiple": False},
    {"name": "maskDiameter", "label": "Mask diameter (A)", "pointer": False, "default": 200},
    {"name": "symmetry", "label": "Symmetry", "pointer": False, "default": "c1"},
    {"name": "doCtf", "label": "Do CTF", "pointer": False, "default": True},
    {"name": "solvent", "label": "Solvent", "pointer": False, "default": 0, "choices": ["none", "flat", "smooth"]},
]}

OUTPUTS = {"31": [{"outputName": "outputParticles", "setClassName": "SetOfParticlesFlex", "size": 400}],
           "40": [{"outputName": "outputVolume", "setClassName": "Volume", "size": None},
                  {"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 10}]}


def links(asked, source):
    return assistant_prepare.links(HELP, asked, source, lambda pid: {"protocolId": pid} if pid in OUTPUTS else None,
                                   lambda pid: OUTPUTS.get(pid, []))


def test_TheInputTakesTheSourcesOutputOnItsOwn():
    assert links(None, "31") == [{"param": "inputParticles", "label": "Input particles", "protocolId": "31",
                                  "output": "outputParticles", "type": "SetOfParticlesFlex", "multiple": False}]
    # Asked: a given output to a given input, also from another protocol
    asked = links([{"protocolId": "31"}, {"param": "referenceVolume", "protocolId": "40", "output": "outputVolume"}],
                  "31")
    assert [(link["param"], link["protocolId"], link["output"]) for link in asked] == [
        ("inputParticles", "31", "outputParticles"), ("referenceVolume", "40", "outputVolume")]


@pytest.mark.parametrize("asked, said", [
    ([{"param": "nope", "protocolId": "31"}], "no input called nope"),
    ([{"param": "referenceVolume", "protocolId": "31"}], "No input of 3D refine takes"),
    ([{"protocolId": "40", "output": "outputMask"}], "has no output outputMask"),
    ([{"protocolId": "99"}], "no protocol 99"),
    ([{"protocolId": "31"}, {"protocolId": "40", "output": "outputParticles"}], "given twice"),
])
def test_AWrongInputIsSaid(asked, said):
    with pytest.raises(ProposalError, match=said):
        links(asked, "31")


def test_ValuesAreCheckedAgainstTheNewFormsDefaults():
    checked = assistant_prepare.values(HELP, {"maskDiameter": "180", "symmetry": "C2", "solvent": "Smooth",
                                              "doCtf": "yes"})
    assert {change["name"]: change["to"] for change in checked} == {"maskDiameter": 180, "symmetry": "C2",
                                                                     "solvent": 2}
    assert next(change for change in checked if change["name"] == "solvent")["toText"] == "smooth"
    with pytest.raises(ProposalError, match="takes one of: none, flat, smooth"):
        assistant_prepare.values(HELP, {"solvent": "gaussian"})
    with pytest.raises(ProposalError, match="whole number"):
        assistant_prepare.values(HELP, {"maskDiameter": "big"})
    # A guessed name gets the list of the real ones
    with pytest.raises(ProposalError, match=r"no parameter mask; its parameters: .*maskDiameter \(Mask diameter"):
        assistant_prepare.values(HELP, {"mask": "180"})
    with pytest.raises(ProposalError, match="Input particles is an input"):
        assistant_prepare.values(HELP, {"inputParticles": "31.outputParticles"})


def test_TheCardAndTheProtocolItAdds():
    linked = links(None, "31")
    values = assistant_prepare.values(HELP, {"maskDiameter": "180"})
    card = assistant_prepare.card(7, {"protocolId": "31", "label": "subset"}, HELP, linked, values, "go on")
    assert card["action"] == "next" and card["prepare"] is True and card["nextClassName"] == "ProtRefine"
    assert assistant_prepare.card(7, None, HELP, [], [], "")["prepare"] is False
    protocol = assistant_prepare.workflowProtocol(HELP, linked + [dict(linked[0], param="many", multiple=True)],
                                                  values, 1050)
    assert protocol == {"object.className": "ProtRefine", "object.id": "1050", "object.label": "3D refine",
                        "maskDiameter": 180, "inputParticles": "31.outputParticles", "many": ["31.outputParticles"]}
