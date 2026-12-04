#!/usr/bin/env python3
"""Build the vendor configuration delta package used by the guide.

The CPE expects a USTAR tar with a single member named ``CFG``. The
member content is a newline separated list of ``path=value`` pairs and
must start with the header ``#!file_type=cfg_update_remote``.

Example:
    python build_cfg_tar.py -o ax_delta.tar
    python build_cfg_tar.py -o ax_delta.tar --two-g 4 --five-g 6

Upload the resulting tar with the TR-069 file type
``3 Vendor Configuration File``.
"""

import argparse
import io
import os
import sys
import tarfile

HEADER = "#!file_type=cfg_update_remote"
BASE_PATH = "InternetGatewayDevice.LANDevice.1.WLANConfiguration"
DEFAULT_2G_STD = "b,g,n,ax"
DEFAULT_5G_STD = "a,n,ac,ax"


def build(output="ax_delta.tar", two_g=4, five_g=6,
          two_g_standard=DEFAULT_2G_STD, five_g_standard=DEFAULT_5G_STD,
          member="CFG", verbose=True):
    """Create the tar package and return the output path.

    two_g / five_g are the number of WLANConfiguration instances on each
    radio. Instance numbering is assumed to be contiguous: 1..two_g for
    2.4 GHz and (two_g+1)..(two_g+five_g) for 5 GHz.
    """
    lines = [HEADER]
    for index in range(1, two_g + 1):
        lines.append("%s.%d.Standard=%s" % (BASE_PATH, index, two_g_standard))
    for index in range(two_g + 1, two_g + five_g + 1):
        lines.append("%s.%d.Standard=%s" % (BASE_PATH, index, five_g_standard))

    data = ("\n".join(lines) + "\n").encode("ascii")

    with tarfile.open(output, "w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(data))

    if verbose:
        print("wrote %s (%d bytes), member %r, %d parameters"
              % (output, os.path.getsize(output), member, len(lines) - 1))
        print("--- package content ---")
        print(data.decode("ascii"), end="")
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", "--output", default="ax_delta.tar",
                        help="output tar file (default: ax_delta.tar)")
    parser.add_argument("--two-g", type=int, default=4,
                        help="number of 2.4 GHz WLAN instances (default: 4)")
    parser.add_argument("--five-g", type=int, default=6,
                        help="number of 5 GHz WLAN instances (default: 6)")
    parser.add_argument("--two-g-standard", default=DEFAULT_2G_STD,
                        help="2.4 GHz Standard value (default: b,g,n,ax)")
    parser.add_argument("--five-g-standard", default=DEFAULT_5G_STD,
                        help="5 GHz Standard value (default: a,n,ac,ax)")
    parser.add_argument("--member", default="CFG",
                        help="tar member name (default: CFG; keep this)")
    args = parser.parse_args(argv)
    build(args.output, args.two_g, args.five_g,
          args.two_g_standard, args.five_g_standard, args.member)


if __name__ == "__main__":
    main()
