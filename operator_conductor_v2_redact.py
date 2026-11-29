"""Host-trusted output filter using the existing operator redaction policy."""

import sys
from operator_policy import redact_output


def main():
    data = sys.stdin.buffer.read(131073)
    if len(data) > 131072:
        raise ValueError("Output exceeds filter bound")
    result = redact_output(data.decode("utf-8", errors="strict"))
    sys.stdout.write(result)


if __name__ == "__main__":
    main()
