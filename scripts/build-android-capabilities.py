"""Reproduce the tiny JNI capability probe for each Android ABI using Zig 0.14.1."""
import argparse
import subprocess
from pathlib import Path

TARGETS={"arm64-v8a":"aarch64-linux-android","armeabi-v7a":"arm-linux-androideabi",
         "x86":"x86-linux-android","x86_64":"x86_64-linux-android"}
if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("zig")
    args=cli.parse_args()
    root=Path(__file__).resolve().parents[1]/"android/native"
    for abi,target in TARGETS.items():
        dest=root/abi/"libqunbit-capability.so"
        dest.parent.mkdir(exist_ok=True)
        subprocess.run([args.zig,"cc","-target",target,"-ffreestanding","-nostdlib","-fno-stack-protector",
                        "-fno-unwind-tables","-fno-asynchronous-unwind-tables","-Os","-s","-fPIC","-shared",
                        "-Wl,-z,max-page-size=16384","-Wl,-soname,libqunbit-capability.so",
                        str(root/"qwen-capability.c"),"-o",str(dest)],check=True)

