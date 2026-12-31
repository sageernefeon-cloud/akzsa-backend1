from app import owner


def test_placeholder_is_replaced_with_the_name():
    assert owner.fill("Regards,\n[Your Name]", "Asha Rao") == "Regards,\nAsha Rao"
    assert owner.fill("Dear [name], from [ your full name ]", "Ravi") == "Dear [name], from Ravi"


def test_without_a_name_nothing_changes():
    assert owner.fill("[Your Name]", "") == "[Your Name]"
    assert owner.account_name(None) == ""


def test_name_is_cleaned_before_it_reaches_the_prompt():
    assert owner.clean(' Ravi\n[x] "Kumar" ') == "Ravi x Kumar"


import json
from unittest import mock

import app.main as main
from tests.test_quota_billing import Base


class _Reply:
    status_code = 200

    def __init__(self, content):
        self.content = content

    def json(self):
        return {"choices": [{"message": {"content": self.content}}]}


class SignedInNameTests(Base):
    def test_chat_tool_and_command_use_the_account_name(self):
        headers, _ = self.signup()
        sent = []
        command = {"kind": "generate_text", "text": "Regards,\n[Your Name]", "confidence": 0.95, "length": "short"}
        answers = iter(["Regards,\n[Your Name]", json.dumps({"text": "Regards,\n[Your Name]"}), json.dumps(command)])

        class Client:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, *a, **k):
                sent.append(k["json"])
                return _Reply(next(answers))

        with mock.patch.object(main, "GROQ_API_KEY", "test"), mock.patch.object(main.httpx, "AsyncClient", Client), \
                mock.patch.object(main, "pooled_client", lambda *a, **k: Client()):
            chat = self.client.post("/v1/ai/chat", headers=headers, json={"messages": [{"role": "user", "content": "write a leave letter"}]})
            tool = self.client.post("/v1/ai/transform", headers=headers, json={"task": "structure", "style": "email", "text": "leave tomorrow"})
            cmd = self.client.post("/v1/commands/interpret", headers=headers, json={"transcript": "write a short regards line", "mode": "write"})
        self.assertEqual(chat.json()["reply"], "Regards,\nAsha Rao")
        self.assertEqual(tool.json()["text"], "Regards,\nAsha Rao")
        self.assertEqual(cmd.json()["action"]["text"], "Regards,\nAsha Rao")
        for body in sent:
            self.assertIn("Asha Rao", json.dumps(body["messages"]))
