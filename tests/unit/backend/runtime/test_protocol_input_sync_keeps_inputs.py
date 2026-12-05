"""A save that does not mention an input keeps the connection stored for it."""
from app.backend.runtime.protocol_input_sync_service import RuntimeProtocolInputSyncService


class FakeResolver:
    def __init__(self, refs):
        self.refs = refs

    def loadInputRefsByInputName(self, mapper, projectId, protocolDbId):
        return self.refs


def _keep(params, refs):
    return RuntimeProtocolInputSyncService._keepStoredInputsNotSent(
        mapper=object(), projectId=7, protocolDbId=180, params=params, pointerResolver=FakeResolver(refs))


def test_AnInputNotSentKeepsItsStoredConnection():
    refs = {"inputMovies": [{"parentProtocolId": "216", "parentOutputName": "outputMovies"}]}

    assert _keep({"_queueName": "debug"}, refs) == {"_queueName": "debug", "inputMovies": "216.outputMovies"}


def test_AnInputSentKeepsTheRequestValueEvenWhenEmpty():
    refs = {"inputMovies": [{"parentProtocolId": "216", "parentOutputName": "outputMovies"}]}

    assert _keep({"inputMovies": None}, refs) == {"inputMovies": None}
    assert _keep({"inputMovies": "30.outputMovies"}, refs) == {"inputMovies": "30.outputMovies"}


def test_ListInputsKeepEveryStoredItem():
    refs = {"inputSets": [{"parentProtocolId": "4", "parentOutputName": "outputParticles"},
                          {"parentProtocolId": "9", "parentOutputName": "outputParticles"}]}

    assert _keep({}, refs) == {"inputSets": ["4.outputParticles", "9.outputParticles"]}
