#!/bin/bash
# Запуск коллекции ПМИ. Не закрывайте это окно Терминала, пока работаете с коллекцией.
cd "$(dirname "$0")" || exit 1
if xcrun --find python3 >/dev/null 2>&1 || [ -x /usr/local/bin/python3 ] || [ -x /opt/homebrew/bin/python3 ]; then
  exec python3 serve.py
elif command -v node >/dev/null 2>&1; then
  exec node serve.cjs
else
  echo "Не найден ни Python 3, ни Node.js. Установите один из них — см. INSTRUCTION.md, шаг 2."
  read -r -p "Нажмите Enter, чтобы закрыть"
fi
