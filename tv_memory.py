#!/usr/bin/env python3
"""Terminal Velocity's long-term memory, kept in ChromaDB (run with Aura's .venv311 python).
Its own folder (my_memory_tv) so Aura's memories are never touched.
  tv_memory.py load                 -> prints JSON: learned names, last thing opened, working folder
  tv_memory.py alias SPOKEN REAL    -> remembers that SPOKEN means REAL
  tv_memory.py state JSON           -> remembers the last thing opened and the working folder
Never raises: any problem prints nothing and exits 0, so the client is never affected."""
import json, os, sys, time

DB = os.environ.get("TV_MEMORY_DIR", os.path.expanduser("~/Myscripts/my_memory_tv"))


class _Flat:  # no model download: we only look things up by id/metadata, never by meaning
    def __call__(self, input):
        return [[0.0, 1.0] for _ in input]

    def name(self):
        return "tv-flat"

    def embed_query(self, input):
        return self(input)

    def embed_documents(self, input):
        return self(input)

    @staticmethod
    def build_from_config(config):
        return _Flat()

    def get_config(self):
        return {}

    @staticmethod
    def is_legacy():
        return False


def coll():
    import chromadb
    os.makedirs(DB, exist_ok=True)
    c = chromadb.PersistentClient(path=DB)
    try:
        return c.get_or_create_collection("tv_memory", embedding_function=_Flat())
    except Exception:
        return c.get_or_create_collection("tv_memory")


def main():
    a = sys.argv[1:]
    if not a:
        return
    col = coll()
    if a[0] == "load":
        out = {"aliases": {}, "state": {}}
        got = col.get(include=["metadatas"])
        for m in got.get("metadatas") or []:
            if m.get("kind") == "alias":
                out["aliases"][m["spoken"]] = m["real"]
            elif m.get("kind") == "state":
                out["state"] = {k: m[k] for k in ("last", "root", "t") if k in m}
        print(json.dumps(out))
    elif a[0] == "alias" and len(a) >= 3:
        s, r = a[1].strip().lower(), a[2].strip()
        col.upsert(ids=["alias:" + s], documents=[f"{s} means {r}"],
                   metadatas=[{"kind": "alias", "spoken": s, "real": r, "t": time.time()}])
    elif a[0] == "state" and len(a) >= 2:
        d = json.loads(a[1])
        md = {"kind": "state", "last": str(d.get("last", "")), "root": str(d.get("root", "")), "t": float(d.get("t", time.time()))}
        col.upsert(ids=["state"], documents=["last opened and working folder"], metadatas=[md])


try:
    main()
except Exception:
    pass
