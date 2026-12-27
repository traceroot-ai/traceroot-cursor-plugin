#!/bin/sh
# Runtime setup is explicit; permission hooks never install dependencies.
runtime_file="${HOME}/.traceroot-cursor/python-path"
[ -r "$runtime_file" ] || exit 1
IFS= read -r python < "$runtime_file" || exit 1
case "$python" in
  /*) ;;
  *) exit 1 ;;
esac
[ -x "$python" ] || exit 1
exec "$python" -I -m traceroot_cursor.cli --plugin hook
