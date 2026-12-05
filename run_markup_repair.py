#!/usr/bin/env python3
"""
Пересчёт продажных цен в таблице по текущим правилам наценки.

Правило наценки меняется в коде, но в таблице уже лежат цены, посчитанные
по старому. Новая наценка подействует только на те позиции, которые
поставщик пришлёт заново, — а он может не присылать их месяцами. Остальные
живут со старой ценой, и покупатель, сверяющий наш прайс с чужим, видит
расхождение раньше нас.

Скрипт берёт закупочную цену из столбца purchase_price, считает продажную
заново и показывает разницу. Строки без закупочной цены пересчитать нельзя
— они выводятся отдельным списком.

Usage:
  python run_markup_repair.py           # предпросмотр, только звук
  python run_markup_repair.py --apply
  python run_markup_repair.py --all     # все категории, не только звук
  python run_markup_repair.py --all --apply
"""

import os
import sys

from dotenv import load_dotenv
load_dotenv()

from services.price_parser import (
    apply_markup, is_audio,
    AUDIO_FLAT_MARKUP, AUDIO_FLAT_FROM, AUDIO_FLAT_TO,
)
from services.sheets_manager import authorize_gspread


def col_letter(index: int) -> str:
    """0 → A, 25 → Z, 26 → AA. Односимвольной формулы тут не хватает."""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def _price_for(row: dict, purchase: int) -> int:
    """Продажная цена по текущим правилам — тем же, что при разборе прайса."""
    item = {
        "price":         str(purchase),
        "memory":        row.get("memory", "-") or "-",
        "title":         row.get("title", ""),
        "item_group_id": row.get("item_group_id", ""),
    }
    return int(apply_markup([item])[0]["price"])


def main() -> int:
    apply   = "--apply" in sys.argv
    all_cat = "--all" in sys.argv

    gc = authorize_gspread()
    if not gc:
        print("❌ Нет доступа к Google Sheets — проверь GOOGLE_CREDENTIALS_JSON в .env")
        return 1

    spreadsheet_id = os.getenv("SPREADSHEET_ID")
    if not spreadsheet_id:
        print("❌ SPREADSHEET_ID не задан в .env")
        return 1

    print("🔗 Подключаемся к Google Sheets...")
    ws = gc.open_by_key(spreadsheet_id).worksheet("vnxSHOP")
    all_values = ws.get_all_values()
    if not all_values:
        print("❌ Таблица пустая")
        return 1

    header = all_values[0]
    for name in ("price", "purchase_price"):
        if name not in header:
            print(f"❌ Столбец '{name}' не найден в первой строке")
            return 1
    price_letter = col_letter(header.index("price"))

    print(f"   правило для звука: +{AUDIO_FLAT_MARKUP} ₽ "
          f"на диапазоне {AUDIO_FLAT_FROM}–{AUDIO_FLAT_TO} ₽")
    print(f"   считаем: {'все категории' if all_cat else 'только наушники и звук'}\n")

    changes = []      # (строка, название, закуп, было, станет)
    no_purchase = []  # (строка, название) — пересчитать нечем
    skipped = 0       # не наш раздел, но цена разошлась бы

    for n, raw in enumerate(all_values[1:], start=2):
        row = {col: (raw[j] if j < len(raw) else "") for j, col in enumerate(header)}
        if not row.get("id"):
            continue

        name = row.get("item_group_id") or row.get("title") or "?"
        audio = is_audio(row)

        digits = "".join(c for c in str(row.get("purchase_price", "")) if c.isdigit())
        if not digits:
            if audio or all_cat:
                no_purchase.append((n, name))
            continue
        purchase = int(digits)

        now_digits = "".join(c for c in str(row.get("price", "")) if c.isdigit())
        now = int(now_digits) if now_digits else 0
        want = _price_for(row, purchase)
        if want == now:
            continue

        if not (audio or all_cat):
            skipped += 1
            continue
        changes.append((n, name, purchase, now, want))

    # ── Что получилось ───────────────────────────────────────────────────────
    if no_purchase:
        print(f"⚠️  Без закупочной цены — пересчитать нечем: {len(no_purchase)}\n")
        for n, name in no_purchase[:15]:
            print(f"     [строка {n:>4}]  {name[:50]}")
        if len(no_purchase) > 15:
            print(f"     ... и ещё {len(no_purchase) - 15}")
        print("\n   Цена станет верной, когда поставщик пришлёт позицию заново.\n")

    if not changes:
        print("✅ Все цены уже сходятся с текущими правилами.")
        if skipped:
            print(f"   (вне звука разошлось бы {skipped} строк — "
                  f"посмотреть: --all)")
        return 0

    print("=" * 74)
    print(f"  Пересчёт: {len(changes)} строк")
    print("=" * 74)
    print(f"\n  {'строка':>7}  {'товар':<34}{'закуп':>8}{'было':>9}"
          f"{'станет':>9}{'разница':>9}")
    total = 0
    for n, name, purchase, now, want in changes:
        total += want - now
        print(f"  {n:>7}  {name[:33]:<34}{purchase:>8}{now:>9}{want:>9}"
              f"{want - now:>+9}")

    print(f"\n   Наценка была {sum(c[3] - c[2] for c in changes)} ₽ в сумме, "
          f"станет {sum(c[4] - c[2] for c in changes)} ₽.")
    print(f"   Сумма прайса изменится на {total:+} ₽.")
    if skipped:
        print(f"   Вне звука разошлось бы ещё {skipped} строк — посмотреть: --all")

    if not apply:
        print("\n🔍 Это ПРЕДПРОСМОТР — в таблицу ничего не записано.")
        print("   Записать:  python run_markup_repair.py"
              f"{' --all' if all_cat else ''} --apply")
        return 0

    print("\n⏳ Записываем...")
    ws.batch_update(
        [{"range": f"{price_letter}{n}", "values": [[str(want)]]}
         for n, _, _, _, want in changes],
        value_input_option="RAW",
    )
    print(f"✅ Обновлено строк: {len(changes)}")
    print("\n   Чтобы новые цены ушли в канал:")
    print("   systemctl restart vnx-apple-shop.service")
    print("   touch /opt/vnxChooseApple_bot/data/publish_now.flag")
    return 0


if __name__ == "__main__":
    sys.exit(main())
