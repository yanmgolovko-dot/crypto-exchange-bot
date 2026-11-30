"""Customer-facing position in the administrative queue."""


def queue_status_text(position: int | None) -> str:
    if position == 1:
        return "Ваше место в очереди: №1. Заявка у администраторов."
    if position:
        return f"Ваше место в очереди: №{position}. Перед вами: {position - 1}."
    return ""


async def customer_queue_note(db, user_id: int, order_id: int) -> str:
    positions = await db.admin_queue.positions(user_id)
    status = queue_status_text(positions.get(order_id))
    if status:
        return f"\n\n{status}\nАктуальное место можно посмотреть по кнопке «Статус заявки»."
    return ""
