"""Find or verify the overseas delivery chat without exposing a chat ID."""

import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

from openpyxl import Workbook
import requests

from valuation.delivery import DeliveryError, Telegram


def requested_chat(updates, code, now):
    chats = set()
    for update in updates:
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id = chat.get("id")
        sent = message.get("date")
        if (message.get("text") == f"/start {code}" and chat.get("type") == "private"
                and type(chat_id) is int and chat_id > 0 and sender.get("id") == chat_id
                and type(sent) is int and now - 86400 <= sent <= now):
            chats.add(chat_id)
    if len(chats) != 1:
        raise DeliveryError("유효한 설정 링크로 시작한 1:1 대화를 하나 확인해야 합니다")
    return chats.pop()


def setup_updates(bot):
    # Read without an offset so this setup does not acknowledge other bots' updates.
    try:
        response = bot.session.get(bot.base + "getUpdates", params={"limit": 100, "timeout": 0},
                                   timeout=(5, 15), allow_redirects=False)
    except requests.RequestException:
        raise DeliveryError("Telegram getUpdates 연결 실패") from None
    if response.status_code != 200:
        raise DeliveryError(f"Telegram getUpdates HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        raise DeliveryError("Telegram getUpdates 응답 형식 오류") from None
    if not isinstance(payload, dict) or not payload.get("ok") or not isinstance(payload.get("result"), list):
        raise DeliveryError("텔레그램 설정 응답 형식 오류")
    return payload["result"]


def send_test_document(bot):
    with TemporaryDirectory() as folder:
        path = Path(folder) / "overseas_valuation_delivery_test.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "개인 전송 테스트"
        sheet["A1"] = "해외기업 밸류에이션 개인 전송 테스트"
        sheet["A2"] = "자동화 엑셀 첨부 확인용"
        sheet.column_dimensions["A"].width = 45
        workbook.save(path)
        workbook.close()
        bot.send_document(path, "[테스트] 해외기업 밸류에이션 개인 엑셀 전송")
    print("Private Telegram test document accepted")


def setup():
    code = os.getenv("TELEGRAM_START_CODE", "")
    if code and not re.fullmatch(r"[A-Za-z0-9_-]{20,48}", code):
        raise DeliveryError("텔레그램 설정 코드 형식 오류")
    test_document = os.getenv("TELEGRAM_TEST_DOCUMENT") == "true"
    if test_document and (code or os.getenv("TELEGRAM_LOOKUP_ONLY") == "true"):
        raise DeliveryError("테스트 파일 전송은 개인 대화 연결 확인과 함께 실행하세요")
    if (os.getenv("TELEGRAM_OVERSEAS_CHAT_ID") or test_document) and not code:
        destination = Telegram(private=True)
        destination.check_permission()
        print("Private Telegram destination verified")
        if test_document:
            send_test_document(destination)
        return
    # The public chat ID is used only to construct the existing transport.
    # setup uses getMe, getUpdates and an explicit private recipient.
    bot = Telegram()
    if not code:
        username = bot._call("getMe").get("username", "")
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            raise DeliveryError("텔레그램 봇 사용자 이름 확인 실패")
        print(f"Telegram setup bot: @{username}")
        return
    chat_id = requested_chat(setup_updates(bot), code, int(time.time()))
    if os.getenv("TELEGRAM_LOOKUP_ONLY") == "true":
        print("Matching private chat verified without sending")
        return
    bot._call("sendMessage", {"chat_id": str(chat_id),
        "text": f"해외주식 밸류에이션 보관용 개인 대화 ID: {chat_id}\n"
                "GitHub의 TELEGRAM_OVERSEAS_CHAT_ID Secret에 이 숫자를 저장하세요."})
    print("Setup ID delivered to the matching private chat")


if __name__ == "__main__":
    try:
        setup()
    except DeliveryError as error:
        raise SystemExit(str(error)) from None
