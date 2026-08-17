"""Dev seed: registers consent for the demo destination number so the README curl example
works right after `docker compose up`. Reads settings from the environment / .env."""

from __future__ import annotations

import structlog

from sms.config.composition import build_components
from sms.config.settings import load_settings

_logger = structlog.get_logger("seed")

DEMO_NUMBERS = ["+14155552671"]
CONSENT_TEXT = "Dev seed: I agree to receive transactional SMS from this test system."


def main() -> None:
    components = build_components(load_settings())
    try:
        for number in DEMO_NUMBERS:
            components.register_consent_use_case().execute(
                phone=number, consent_text=CONSENT_TEXT, actor="seed-script"
            )
            _logger.info("seeded_consent", phone=number)
    finally:
        components.close()


if __name__ == "__main__":
    main()
