from pydantic import BaseModel, ConfigDict, Field


class TelegramModel(BaseModel):
    # Telegram adds fields over time. Unknown fields are ignored, never persisted.
    model_config = ConfigDict(extra="ignore")


class Actor(TelegramModel):
    id: int = Field(gt=0, le=2**52 - 1, strict=True)
    is_bot: bool = False


class Chat(TelegramModel):
    id: int = Field(ge=-(2**52 - 1), le=2**52 - 1, strict=True)
    type: str


class Contact(TelegramModel):
    user_id: int | None = None


class SuccessfulPayment(TelegramModel):
    currency: str = Field(max_length=3)
    total_amount: int = Field(gt=0, strict=True)
    invoice_payload: str = Field(max_length=128)
    telegram_payment_charge_id: str = Field(min_length=1, max_length=256)


class Message(TelegramModel):
    from_: Actor = Field(alias="from")
    chat: Chat
    text: str | None = Field(default=None, max_length=4096)
    contact: Contact | None = None
    successful_payment: SuccessfulPayment | None = None


class PreCheckout(TelegramModel):
    id: str = Field(min_length=1, max_length=256)
    from_: Actor = Field(alias="from")
    currency: str = Field(max_length=3)
    total_amount: int = Field(gt=0, strict=True)
    invoice_payload: str = Field(max_length=128)


class Update(TelegramModel):
    update_id: int = Field(ge=0, le=2**63 - 1, strict=True)
    message: Message | None = None
    pre_checkout_query: PreCheckout | None = None
