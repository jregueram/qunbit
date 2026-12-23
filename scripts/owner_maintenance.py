"""Explicit owner maintenance: foreground only, same durable fence."""
import argparse
import json
import subprocess
import sys
from scripts import maintenance_coordination as mc
from scripts.specialized_maintenance import specialized_operation

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--note",required=True)
    parser.add_argument("argv",nargs=argparse.REMAINDER)
    args=parser.parse_args()
    argv=args.argv[1:] if args.argv[:1]==["--"] else args.argv
    if not argv:
        parser.error("foreground command required")
    try:
        with specialized_operation(mc.DEFAULT,"owner: "+args.note,owner_manual=True) as gate:
            if not gate.acquired:
                print(json.dumps({"ok":False,"reason":gate.reason}))
                return 3
            code=subprocess.run(argv,cwd=mc.ROOT,env=gate.child_env(),check=False).returncode
            if code:
                raise subprocess.CalledProcessError(code,argv)
        print(json.dumps({"ok":True,"operation_id":gate.operation_id,"exit_code":0}))
        return 0
    except subprocess.CalledProcessError as exc:
        print(json.dumps({"ok":False,"exit_code":exc.returncode,"needs_review":True}))
        return 3

if __name__=="__main__":
    sys.exit(main())
