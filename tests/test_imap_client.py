import ssl
from unittest.mock import MagicMock, patch

import pytest
from src.adapters.imap_client import ImapClient


def test_mark_as_read_reconnects_on_ssl_eof():
    client = ImapClient(username="u@example.com", password="secret")

    mock_mail_1 = MagicMock()
    mock_mail_1.uid.side_effect = ssl.SSLEOFError("EOF occurred in violation of protocol")

    mock_mail_2 = MagicMock()
    mock_mail_2.uid.return_value = ("OK", [b"1 (UID 3731 FLAGS (\\Seen))"])

    with patch("imaplib.IMAP4_SSL", side_effect=[mock_mail_1, mock_mail_2]) as mock_imap_cls:
        client.connect()
        client.mark_as_read("3731")

    assert mock_imap_cls.call_count == 2
    mock_mail_1.uid.assert_called_once_with("store", "3731", "+FLAGS", "\\Seen")
    mock_mail_2.uid.assert_called_once_with("store", "3731", "+FLAGS", "\\Seen")


def test_mark_as_read_raises_after_second_failure():
    client = ImapClient(username="u@example.com", password="secret")

    mock_mail_1 = MagicMock()
    mock_mail_1.uid.side_effect = ssl.SSLEOFError("EOF occurred in violation of protocol")

    mock_mail_2 = MagicMock()
    mock_mail_2.uid.side_effect = ssl.SSLEOFError("Still broken")

    with patch("imaplib.IMAP4_SSL", side_effect=[mock_mail_1, mock_mail_2]):
        client.connect()
        with pytest.raises(ssl.SSLEOFError):
            client.mark_as_read("3731")


def test_fetch_unread_uses_uid_commands():
    client = ImapClient(username="u@example.com", password="secret")
    mock_mail = MagicMock()
    raw_msg = (
        b"From: sender@example.com\r\n"
        b"Subject: Test Newsletter\r\n"
        b"Message-ID: <mid-1@example.com>\r\n"
        b"Date: Sat, 28 Nov 2026 10:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Hello body"
    )
    mock_mail.uid.side_effect = [
        ("OK", [b"101"]),
        ("OK", [(b"1 (UID 101 BODY[] {100})", raw_msg), b")"]),
    ]

    with patch("imaplib.IMAP4_SSL", return_value=mock_mail):
        client.connect()
        emails = client.fetch_unread(sender_filter="sender@example.com")

    assert len(emails) == 1
    assert emails[0].eid == "101"
    assert emails[0].message_id == "<mid-1@example.com>"
    assert mock_mail.uid.call_args_list[0][0] == ("search", None, '(UNSEEN FROM "sender@example.com")')
    assert mock_mail.uid.call_args_list[1][0] == ("fetch", "101", "(BODY.PEEK[])")


def test_imap_charset_decoding_and_search_sanitization():
    client = ImapClient(username="u@example.com", password="secret")
    mock_mail = MagicMock()
    raw_msg = (
        b"From: sender@example.com\r\n"
        b"Subject: Test Latin1\r\n"
        b"Message-ID: <mid-2@example.com>\r\n"
        b"Date: Fri, 11 Dec 2026 10:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=iso-8859-1\r\n\r\n"
        + "Città e caffè".encode("iso-8859-1")
    )
    mock_mail.uid.side_effect = [
        ("OK", [b"102"]),
        ("OK", [(b"1 (UID 102 BODY[] {100})", raw_msg), b")"]),
    ]

    with patch("imaplib.IMAP4_SSL", return_value=mock_mail):
        client.connect()
        emails = client.fetch_unread(sender_filter='sender"injected\r\n@example.com')

    assert len(emails) == 1
    assert emails[0].body == "Città e caffè"
    assert mock_mail.uid.call_args_list[0][0] == ("search", None, '(UNSEEN FROM "senderinjected@example.com")')


def test_fetch_unread_batches_multiple_uids():
    client = ImapClient(username="u@example.com", password="secret")
    mock_mail = MagicMock()
    raw_msg_1 = (
        b"From: sender@example.com\r\n"
        b"Subject: First\r\n"
        b"Message-ID: <mid-101@example.com>\r\n"
        b"Date: Sat, 28 Nov 2026 10:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Body 1"
    )
    raw_msg_2 = (
        b"From: sender@example.com\r\n"
        b"Subject: Second\r\n"
        b"Message-ID: <mid-102@example.com>\r\n"
        b"Date: Sat, 28 Nov 2026 10:05:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Body 2"
    )
    mock_mail.uid.side_effect = [
        ("OK", [b"101 102"]),
        (
            "OK",
            [
                (b"1 (UID 101 BODY[] {100})", raw_msg_1),
                b")",
                (b"2 (UID 102 BODY[] {100})", raw_msg_2),
                b")",
            ],
        ),
    ]

    with patch("imaplib.IMAP4_SSL", return_value=mock_mail):
        client.connect()
        emails = client.fetch_unread(sender_filter="sender\\@example.com")

    assert [e.eid for e in emails] == ["101", "102"]
    assert [e.body for e in emails] == ["Body 1", "Body 2"]
    assert mock_mail.uid.call_args_list[0][0] == ("search", None, '(UNSEEN FROM "sender@example.com")')
    assert mock_mail.uid.call_args_list[1][0] == ("fetch", "101,102", "(BODY.PEEK[])")


def test_connect_disconnects_on_login_failure():
    client = ImapClient(username="u@example.com", password="bad")
    mock_mail = MagicMock()
    mock_mail.login.side_effect = RuntimeError("auth failed")

    with patch("imaplib.IMAP4_SSL", return_value=mock_mail):
        with pytest.raises(RuntimeError, match="auth failed"):
            client.connect()

    assert client.mail is None
    mock_mail.logout.assert_called_once()


