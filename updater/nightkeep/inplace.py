"""python inplace.py <copy> <real folder> <command...>: run a command that finds the copy where the real folder is.

Programs store the path of their data in the data. Under another path a trial would fail where the real start works, or
follow such a path to the owner's real files. Linux only: a mount that nobody but this command sees. No root needed.
Leaves with code 97 before the command starts if the system does not allow it.
"""
import ctypes
import os
import signal
import sys

NEWNS, NEWUSER, BIND, REC, PRIVATE = 0x20000, 0x10000000, 0x1000, 0x4000, 0x40000


def main(copy: str, real: str, *command: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)

    def must(code):
        if code:
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    try:
        uid, gid = os.geteuid(), os.getegid()
        must(libc.unshare(NEWNS | (NEWUSER if uid else 0)))
        if uid:
            for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
                with open(f"/proc/self/{name}", "w") as f:
                    f.write(text)
        must(libc.mount(b"none", b"/", None, ctypes.c_ulong(REC | PRIVATE), None))
        must(libc.mount(os.fsencode(copy), os.fsencode(real), None, ctypes.c_ulong(BIND | REC), None))
        if not os.path.samestat(os.stat(copy), os.stat(real)):
            raise OSError("the copy did not take the place of the real folder")
        os.chdir(os.getcwd())
        libc.prctl(1, signal.SIGTERM)           # stop the trial if the updater itself is killed
    except (OSError, AttributeError) as e:
        print(f"not in place: {e}", file=sys.stderr)
        raise SystemExit(97)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(*sys.argv[1:])
