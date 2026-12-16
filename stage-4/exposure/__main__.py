"""Entry point: load durable state, then serve on $PORT."""

from __future__ import annotations

import os
import threading

from .api import Handler, Server
from .model import Model
from .store import Store


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    state_dir = os.environ.get("STATE_DIR", "/data")
    store = Store(os.path.join(state_dir, "exposure.db"))
    model = Model()
    loaded = store.load(model)
    lock = threading.RLock()
    server = Server(("0.0.0.0", port), Handler, model, store, lock)
    print(f"exposure stage-1 listening on :{port}"
          f" (state {'loaded' if loaded else 'fresh'} at {state_dir})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()