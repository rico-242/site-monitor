import json
import smtplib
from email.message import EmailMessage
import requests

def send_email(config, subject, body):
    """Sends an email notification."""
    email_conf = config.get('notifications', {}).get('email', {})
    if not email_conf.get('enabled'):
        return

    msg = EmailMessage()
    msg.set_content(body)
    msg['Subject'] = subject
    msg['From'] = email_conf['smtp_user']
    msg['To'] = ', '.join(email_conf['recipients'])

    try:
        with smtplib.SMTP(email_conf['smtp_server'], email_conf['smtp_port']) as s:
            s.starttls()
            s.login(email_conf['smtp_user'], email_conf['smtp_password'])
            s.send_message(msg)
        print(f"[email] Sent notification to {len(email_conf['recipients'])} recipient(s).")
    except Exception as e:
        print(f"[email] ERROR: Failed to send email: {e}")


def send_slack(config, message):
    """Sends a Slack notification via webhook."""
    slack_conf = config.get('notifications', {}).get('slack', {})
    if not slack_conf.get('enabled'):
        return

    webhook_url = slack_conf.get('webhook_url')
    if not webhook_url or 'YOUR/SLACK/WEBHOOK_URL' in webhook_url:
        print("[slack] ERROR: Webhook URL is not configured.")
        return
        
    payload = {"text": message}
    try:
        response = requests.post(webhook_url, json=payload)
        response.raise_for_status()
        print("[slack] Sent notification.")
    except Exception as e:
        print(f"[slack] ERROR: Failed to send Slack message: {e}")


def send_alert(config, message):
    """General function to send all configured alerts."""
    print(f"[alert] Firing alert: {message}")
    send_email(config, "Network Alert", message)
    send_slack(config, message)