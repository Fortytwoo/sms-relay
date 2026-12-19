"""Internal SQLite adapter for the JVM host suite. Each subprocess owns one temp DB connection."""
import base64
import os
from pathlib import Path
import sqlite3
import sys


def encode(value):
    if value is None:
        return "-"
    return base64.b64encode(str(value).encode()).decode()


def decode(value):
    return None if value == "-" else base64.b64decode(value).decode()


def main():
    with sqlite3.connect(sys.argv[1], isolation_level=None) as db:
        for line in sys.stdin:
            try:
                statement, *arguments = map(decode, line.rstrip("\n").split("\t"))
                cursor = db.execute(statement, arguments)
                if (statement.startswith("INSERT OR REPLACE INTO metadata") and
                        "configuration_generation" in arguments and Path(sys.argv[1] + ".interrupt").exists()):
                    os._exit(86)  # kill the writer with an open, uncommitted SQLite transaction
                rows = cursor.fetchall()
                print("OK", cursor.rowcount, cursor.lastrowid or 0, len(rows), sep="\t")
                for row in rows:
                    print("\t".join(map(encode, row)))
            except sqlite3.Error as error:
                print("ERR", encode(str(error)), sep="\t")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
