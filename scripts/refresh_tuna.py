"""Refresh Tuna availability and collect already submitted synthetic jobs."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO

from engines.quantum import tuna_research93 as qi


def refresh(root=qi.ROOT):
    directory = qi.directory(root)
    with closing(qi.connect(directory)) as db:
        pending = db.execute(
            "SELECT 1 FROM jobs WHERE job_id IS NOT NULL AND "
            "status NOT IN ('completed','failed','cancelled') LIMIT 1"
        ).fetchone()
    if pending:
        from quantuminspire.api import Api
        api = Api()
        if qi.authenticated(api):
            try:
                return qi.collect(api, directory)
            except Exception as exc:
                result=qi.status(root,api)
                result["collection_error"]=type(exc).__name__
                qi.save(directory,result)
                return result
    return qi.status(root)


def main():
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        result = refresh()
    return 0 if result["status"] == "authenticated" and not result.get("collection_error") and not result.get("receipt_error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
