#!/usr/bin/env bash
# Install the `vortexcode` command for the current user (Linux / macOS).
# The command runs the repo's universal launcher, which opens the interactive
# Textual CLI (classic prompt_toolkit shell stays available via --legacy-ui).
set -eu

SCRIPT_DIR="$(cd -P "$(dirname "$0")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
TARGET="${BIN_DIR}/vortexcode"

mkdir -p "$BIN_DIR"
cat > "$TARGET" <<EOF
#!/usr/bin/env bash
exec python3 "${SCRIPT_DIR}/VortexCode.py" "\$@"
EOF
chmod +x "$TARGET"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo "ВНИМАНИЕ: $BIN_DIR нет в PATH."
    echo "Добавь в ~/.bashrc или ~/.zshrc:  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac

echo "Готово: команда vortexcode -> $TARGET"
echo "Проверка: открой новое окно терминала и введи:  vortexcode"
