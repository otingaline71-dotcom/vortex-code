#!/usr/bin/env bash
# Install the `vortex` and `vortexcode` commands for the current user (Linux / macOS).
# The commands run the repo's universal launcher, which opens the interactive
# Textual CLI (classic prompt_toolkit shell stays available via --legacy-ui).
set -eu

SCRIPT_DIR="$(cd -P "$(dirname "$0")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
PARENT_DIR="$(dirname "$SCRIPT_DIR")"

mkdir -p "$BIN_DIR"
for NAME in vortex vortexcode; do
    TARGET="${BIN_DIR}/${NAME}"
    cat > "$TARGET" <<EOF
#!/usr/bin/env bash
# VortexCode launcher (\${0##*/}); locates the project folder automatically.
set -e
PROJECT="${SCRIPT_DIR}"
TARGET="\$PROJECT/VortexCode.py"
if [ ! -f "\$TARGET" ]; then
    shopt -s nullglob
    for candidate in "${PARENT_DIR}"/vortex-code-main*/VortexCode.py; do
        if [ -f "\$candidate" ]; then TARGET="\$candidate"; break; fi
    done
fi
if [ ! -f "\$TARGET" ]; then
    echo "VortexCode: не найден VortexCode.py (ожидается в \$PROJECT)" >&2
    exit 1
fi
exec python3 "\$TARGET" "\$@"
EOF
    chmod +x "$TARGET"
    echo "Готово: команда ${NAME} -> ${TARGET}"
done

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo "ВНИМАНИЕ: $BIN_DIR нет в PATH."
    echo "Добавь в ~/.bashrc или ~/.zshrc:  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac

echo "Проверка: открой новое окно терминала и введи:  vortex"
