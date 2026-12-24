# ADR: all-or-nothing резервирование (US-B2B-08)

## Контекст

`POST /api/v1/inventory/reserve` должен атомарно резервировать несколько SKU: либо все позиции, либо 409 без частичных изменений; при `active_quantity=0` — outbox `SKU_OUT_OF_STOCK`.

## Альтернативы

1. **Одна транзакция + `SELECT FOR UPDATE`** по всем `sku_id`, затем мутации — строгие блокировки строк до коммита.
2. **Оптимистическая блокировка + retry** (version column) — меньше блокировок, больше ретраев при гонках.
3. **Двухфазный commit / saga** — избыточно для синхронного inventory API первой итерации.

## Решение

Выбрана **одна DB-транзакция с `SELECT FOR UPDATE`**: сначала lock+validate всех SKU, потом apply; при нехватке — `409` без записи резервов (`OUT_OF_STOCK` если available=0, иначе `INSUFFICIENT_STOCK`).

## Критерии

- **Конкурентность**: FOR UPDATE сериализует конфликтующие checkout по одним SKU и предотвращает double-sell последнего остатка.
- **Сложность**: один request-path без retry-оркестрации и без 2PC; идемпотентность отдельно через `idempotency_key`.

## Дополнение (фидбек ментора): конкурентность на SQLite

`SELECT ... FOR UPDATE` на SQLite (дефолтный `DATABASE_URL`) ничего не блокирует, поэтому read-check-write по остатку допускал oversell. Теперь:

- reserve/unreserve выполняются под процессным `RLock`, а SKU читаются в порядке `id` с `FOR UPDATE` (на PostgreSQL это даёт построчную сериализацию без дедлоков);
- сама мутация — условный `UPDATE skus SET reserved_quantity = reserved_quantity ± q WHERE ... stock - reserved >= q` (для unreserve `reserved >= q`); `rowcount != 1` → откат всей транзакции и `409`. Счётчик корректен и при нескольких процессах;
- идемпотентность: запись `IdempotencyRecord` (unique `scope+key`) коммитится вместе с резервом; при `IntegrityError` транзакция откатывается и возвращается сохранённый успешный результат победителя. Ключ reserve старше 1 часа считается новым (TTL по OpenAPI), кроме ключа, по которому товар ещё удерживается: его повтор возвращает сохранённый успех и не создаёт второй резерв;
- события в B2C — transactional outbox (topic `b2c_events`), доставка после commit с ретраями под тем же `idempotency_key`; недоставленное событие не ломает резерв.
