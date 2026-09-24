"""Bootstrap for the overlay test root — runs BEFORE the first viur import.

The overlay is the one feature of this package that cannot be tested against
our own fakes: it patches seams *on a real viur-core*, and its whole design
leans on viur's own ``QueryDefinition``, ``_entryMatchesQuery`` and
``_resort_result``. None of those exist on the stand-ins in
:mod:`viur.light_mock.modules`.

Real viur-core cannot be imported in a bare environment, though — one hurdle,
hit at *import* time, which is why this file does its work at module level
and not in a fixture:

``viur/core/config.py`` (and, at first use, ``viur/core/modules/file.py`` for
its Cloud Storage client) calls ``google.auth.default()`` on import. Without
Application Default Credentials that raises. We hand it anonymous credentials
and a throwaway project id. A credentials-shaped JSON file would have worked
too, but shipping one in a public repo is the wrong direction even when its
contents are fake.

(Until the MongoDB driver migration, a second hurdle lived here:
``viur/core/db/transport.py`` used to build a ``datastore.Client()`` on
import, and ``DATASTORE_EMULATOR_HOST`` pointed that at a dead port so
anything that escaped the stub above failed offline instead of reaching
Google. viur-core's Mongo client is built lazily on first use instead of at
import time and needs no credentials at all, so that env var no longer does
anything and was removed here.)

Why a separate test root at all: ``install_viur_core_mocks()`` writes the fakes
into ``sys.modules`` permanently, with no restore. Once any test in a process
installs them, real viur-core is unreachable for the rest of that process. So
the two kinds of test cannot share a pytest run — see the README for the two
commands CI uses.
"""
import os

os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "light-mock-test")

import google.auth  # noqa: E402
from google.auth.credentials import AnonymousCredentials  # noqa: E402

google.auth.default = lambda *args, **kwargs: (
    AnonymousCredentials(),
    os.environ["GOOGLE_CLOUD_PROJECT"],
)

