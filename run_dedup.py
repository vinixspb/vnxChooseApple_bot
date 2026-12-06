#!/usr/bin/env python3
"""
Товары-двойники в таблице: одна позиция двумя строками.

Откуда берутся. Синхронизация ищет строку по `id`. Если он совпал —
обновляет цену, если нет — дописывает новую строку. Схема `id` за время
жизни таблицы менялась (раньше в него входил регион:
`...-BLUE-INTERNATIONAL`, теперь нет), и каждая позиция, пережившая
смену, получила вторую строку. Старая осталась «в наличии» с ценой,
замороженной на день создания: её `id` больше ни с чем не совпадает,
поэтому цену ей никто не обновляет.

В канале это выглядит как две цены на один товар, и дешевле та, что
верная. Покупатель видит нашу невнимательность раньше нас.

Как отличаем живую строку от мёртвой. Берём поля строки и считаем, какой
`id` по ним построил бы сегодняшний парсер. Совпал — эту строку
синхронизация находит и обновляет, она живая. Не совпал — мёртвая.

Удалять ничего не нужно и опасно: строка может быть в фиде Meta.
Двойники помечаются `out of stock` — в канал и в Mini App они не попадут,
а в таблице останутся.

Usage:
  python run_dedup.py            # предпросмотр
  python run_dedup.py --apply
"""

import os
import re
import sys
from collections import defaultdict

from dotenv import load_dotenv
load_dotenv()

from services.price_parser import _make_id
from services.sheets_manager import authorize_gspread


def col_letter(index: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def product_key(row: dict) -> tuple:
    """
    Что считаем одним и тем же товаром.

    Регион в ключ не входит: он выводится из типа SIM, а не приходит от
    поставщика. Две строки, различающиеся только им, — это одна позиция,
    и как раз их надо свести.
    """
    def norm(value) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip().casefold()

    group = re.sub(r"^apple\s+", "", norm(row.get("item_group_id")))
    return (group, norm(row.get("memory")), norm(row.get("sim")),
            norm(row.get("color")))


def is_live(row: dict) -> bool:
    """Находит ли эту строку синхронизация по id."""
    want = _make_id(
        str(row.get("item_group_id", "")),
        str(row.get("memory", "")),
        str(row.get("sim", "")),
        str(row.get("color", "")),
    )
    return str(row.get("id", "")).strip().upper() == want.upper()


def _price(row: dict) -> int:
    digits = "".join(c for c in str(row.get("price", "")) if c.isdigit())
    return int(digits) if digits else 0


def main() -> int:
    apply = "--apply" in sys.argv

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
    if "availability" not in header:
        print("❌ Столбец 'availability' не найден в первой строке")
        return 1
    avail_letter = col_letter(header.index("availability"))

    groups = defaultdict(list)   # ключ товара → [(номер строки, row)]
    in_stock = 0

    for n, raw in enumerate(all_values[1:], start=2):
        row = {col: (raw[j] if j < len(raw) else "") for j, col in enumerate(header)}
        if not row.get("id"):
            continue
        if str(row.get("availability", "")).strip().lower() != "in stock":
            continue
        in_stock += 1
        groups[product_key(row)].append((n, row))

    retire = []     # (номер строки, row) — двойники с живым близнецом
    orphans = []    # дублей нет, но id не совпадает — обновлять её никто не будет
    ambiguous = []  # двойники есть, а живой строки среди них нет

    for key, rows in groups.items():
        live = [(n, r) for n, r in rows if is_live(r)]
        dead = [(n, r) for n, r in rows if not is_live(r)]

        if len(rows) == 1:
            if dead:
                orphans.append(dead[0])
            continue

        if not live:
            ambiguous.append((key, rows))
            continue

        # Живых больше одной быть не может: у них совпал бы и id.
        retire.extend(dead)
        if len(live) > 1:
            retire.extend(live[1:])

    print(f"   строк «в наличии»: {in_stock}")
    print(f"   различных товаров: {len(groups)}\n")

    if ambiguous:
        print(f"⚠️  Двойники без живой строки: {len(ambiguous)} товаров\n")
        print("   Ни один id не совпадает с сегодняшней схемой — какую строку")
        print("   считать верной, автоматически не решить. Трогать не будем.\n")
        for key, rows in ambiguous[:10]:
            name = rows[0][1].get("item_group_id") or "?"
            print(f"     {name[:40]:<42} строки: "
                  f"{', '.join(str(n) for n, _ in rows)}")
        if len(ambiguous) > 10:
            print(f"     ... и ещё {len(ambiguous) - 10}")
        print()

    if orphans:
        print(f"⚠️  Строки, которым цену уже никто не обновит: {len(orphans)}\n")
        print("   id не совпадает со схемой, но двойника нет — позиция в прайсе")
        print("   одна. Цена у неё замерла; станет верной, когда поставщик")
        print("   пришлёт её заново, и тогда же появится двойник.\n")
        for n, row in orphans[:10]:
            name = row.get("item_group_id") or row.get("title") or "?"
            print(f"     [строка {n:>4}]  {name[:38]:<40} {_price(row)} ₽")
        if len(orphans) > 10:
            print(f"     ... и ещё {len(orphans) - 10}")
        print()

    if not retire:
        print("✅ Двойников с живой строкой не найдено.")
        return 0

    print("=" * 76)
    print(f"  Пометить 'out of stock': {len(retire)} строк")
    print("=" * 76)
    print(f"\n  {'строка':>7}  {'товар':<30}{'память':>8}{'цвет':>12}"
          f"{'мёртвая':>10}{'живая':>9}")

    live_by_key = {}
    for key, rows in groups.items():
        for n, r in rows:
            if is_live(r):
                live_by_key[key] = _price(r)
                break

    for n, row in sorted(retire):
        key = product_key(row)
        name = (row.get("item_group_id") or "?").replace("Apple ", "")
        print(f"  {n:>7}  {name[:29]:<30}{row.get('memory', ''):>8}"
              f"{str(row.get('color', ''))[:11]:>12}"
              f"{_price(row):>10}{live_by_key.get(key, 0):>9}")

    if not apply:
        print("\n🔍 Это ПРЕДПРОСМОТР — в таблицу ничего не записано.")
        print("   Записать:  python run_dedup.py --apply")
        return 0

    print("\n⏳ Записываем...")
    ws.batch_update(
        [{"range": f"{avail_letter}{n}", "values": [["out of stock"]]}
         for n, _ in retire],
        value_input_option="RAW",
    )
    print(f"✅ Помечено 'out of stock': {len(retire)} строк")
    print("\n   Чтобы прайс в канале обновился:")
    print("   systemctl restart vnx-apple-shop.service")
    print("   touch /opt/vnxChooseApple_bot/data/publish_now.flag")
    return 0


if __name__ == "__main__":
    sys.exit(main())
