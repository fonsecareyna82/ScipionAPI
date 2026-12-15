"""How every connection to the database is opened, from the API and from the protocols."""

# The connection asks the other end now and then whether it is still there: one whose other end vanished without a
# word (a machine switched off, a network cut) is noticed in about a minute and a half, instead of a query that
# waits for ever
KEEPALIVE_OPTIONS = {
    "keepalives": 1,
    "keepalives_idle": 60,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}

# Seconds waited before each new try when the server dropped a connection: a restart of the server (about half a
# minute in all) is ridden out
RECONNECT_WAITS = (1, 2, 4, 8, 15)
