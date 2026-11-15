#!/bin/sh
# mwd installer (macOS, Linux). Usage: ./install.sh   — run from the unpacked archive.
set -e
cd "$(dirname "$0")"
WHEEL=$(ls mwd-*.whl 2>/dev/null | head -n 1)
[ -n "$WHEEL" ] || { echo "Не найден mwd-*.whl рядом с install.sh"; exit 1; }

if ! command -v uv >/dev/null 2>&1; then
  echo "Нужен uv (менеджер Python-пакетов от Astral)."
  printf "Установить сейчас (curl -LsSf https://astral.sh/uv/install.sh | sh)? [Y/n] "
  read -r a
  case "$a" in n|N|no|нет) echo "Установите uv и запустите install.sh снова."; exit 1;; esac
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

echo "Устанавливаю $WHEEL ..."
uv tool install --force --python 3.12 "mwd[telegram] @ ./$WHEEL"
uv tool update-shell >/dev/null 2>&1 || true
export PATH="$HOME/.local/bin:$PATH"

echo
for tool in claude gh; do
  command -v "$tool" >/dev/null 2>&1 || echo "⚠️  не найден '$tool' — см. INSTALL.md (раздел «Что нужно заранее»)"
done

if [ ! -f "$HOME/.config/mwd/personal.yaml" ]; then
  echo "Первичная настройка:"
  mwd init
else
  echo "Настройки уже есть: ~/.config/mwd/personal.yaml"
fi
echo
echo "Готово. Проверка: mwd doctor   Отчёт за сегодня: mwd run --open"
