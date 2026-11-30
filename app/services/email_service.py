import urllib.request as _urllib
import urllib.error as _urllib_error
import json as _json
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

def send_email(to: str, subject: str, body: str) -> bool:
    """Send a transactional email via Brevo.

    Returns True on success, False on any failure.
    Detailed errors are written to the server log — use the
    /api/auth/email-status and /api/auth/test-email diagnostic
    endpoints to surface Brevo errors without checking Render logs.
    """
    if not settings.MAIL_ENABLED:
        logger.info(f"[EMAIL DISABLED] To: {to} | Subject: {subject}")
        return False
    if not settings.BREVO_API_KEY:
        logger.error(
            "BREVO_API_KEY is not set — email not sent. "
            "Add it as a Render environment variable."
        )
        return False
    to = to.strip() if to else to
    if not to:
        logger.error("send_email: recipient email is empty — email not sent")
        return False
    try:
        payload = _json.dumps({
            "sender": {"name": "Axon WBS", "email": settings.MAIL_FROM},
            "to": [{"email": to}],
            "subject": subject,
            "htmlContent": body
        }).encode("utf-8")
        req = _urllib.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={
                "api-key": settings.BREVO_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )
        with _urllib.urlopen(req, timeout=15) as resp:
            logger.info(f"Email sent to {to}: {subject!r} (HTTP {resp.status})")
        return True
    except _urllib_error.HTTPError as http_err:
        err_body = http_err.read().decode("utf-8", errors="replace")
        logger.error(
            f"Brevo API error sending to {to!r}: "
            f"HTTP {http_err.code} — {err_body} "
            f"(sender={settings.MAIL_FROM!r})"
        )
        return False
    except Exception as e:
        logger.error(f"Email failed to {to!r}: {type(e).__name__}: {e}")
        return False


def _brevo_check() -> dict:
    """Internal — make a cheap Brevo API call to verify connectivity and key.

    Returns {"ok": bool, "http_status": int|None, "detail": str}.
    """
    if not settings.BREVO_API_KEY:
        return {"ok": False, "http_status": None,
                "detail": "BREVO_API_KEY env var is not set on Render."}
    try:
        req = _urllib.Request(
            "https://api.brevo.com/v3/account",
            headers={"api-key": settings.BREVO_API_KEY, "Accept": "application/json"},
        )
        with _urllib.urlopen(req, timeout=10) as resp:
            data = _json.loads(resp.read().decode())
            email = data.get("email", "?")
            plan = (data.get("plan") or [{}])[0].get("type", "?")
            return {"ok": True, "http_status": resp.status,
                    "detail": f"Brevo account OK — {email} ({plan} plan)"}
    except _urllib_error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return {"ok": False, "http_status": e.code,
                "detail": f"Brevo API error {e.code}: {body}"}
    except Exception as e:
        return {"ok": False, "http_status": None,
                "detail": f"{type(e).__name__}: {e}"}


def send_password_reset_email(to: str, name: str, reset_link: str):
    subject = "Reset your Axon WBS password"
    body = f"""
    <div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;background:#f8fafc;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
      <div style="background:linear-gradient(135deg,#091525,#0f2448);padding:32px 36px;text-align:center;">
        <h1 style="color:#fff;font-size:22px;margin:0;letter-spacing:0.04em;">AXON</h1>
        <p style="color:#4a6080;font-size:11px;margin:4px 0 0;letter-spacing:0.08em;">REQUIREMENT &amp; TRACKING SYSTEM</p>
      </div>
      <div style="padding:36px;">
        <p style="font-size:15px;color:#0f172a;margin:0 0 12px;">Hi <strong>{name}</strong>,</p>
        <p style="font-size:14px;color:#334155;margin:0 0 24px;line-height:1.6;">
          We received a request to reset your password for <strong>Axon WBS</strong>.
          Click the button below to set a new password.
        </p>
        <div style="text-align:center;margin:28px 0;">
          <a href="{reset_link}"
             style="display:inline-block;background:linear-gradient(135deg,#1d6ec6,#0d3e7a);
                    color:#fff;font-size:15px;font-weight:700;padding:14px 32px;
                    border-radius:10px;text-decoration:none;letter-spacing:0.01em;">
            Reset My Password
          </a>
        </div>
        <p style="font-size:12px;color:#64748b;margin:0 0 8px;">Or copy this link into your browser:</p>
        <p style="font-size:11px;color:#1d6ec6;word-break:break-all;background:#f1f5f9;
                  padding:10px 12px;border-radius:6px;margin:0 0 24px;">{reset_link}</p>
        <div style="background:#fef9ec;border:1px solid #fde68a;border-radius:8px;padding:12px 14px;margin-bottom:24px;">
          <p style="font-size:12px;color:#92400e;margin:0;">
            <strong>This link expires in 15 minutes.</strong>
            If you did not request a password reset, please ignore this email.
            Your password will remain unchanged.
          </p>
        </div>
        <p style="font-size:13px;color:#94a3b8;margin:0;">Regards,<br><strong style="color:#64748b;">Axon WBS Team</strong><br>
        <span style="font-size:11px;">by Connectome</span></p>
      </div>
    </div>
    """
    return send_email(to, subject, body)

def send_welcome_email(to: str, name: str, temp_password: str, app_url: str):
    subject = "Welcome to Axon WBS — Your Account is Ready"
    body = f"""
    <div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;background:#f8fafc;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
      <div style="background:linear-gradient(135deg,#091525,#0f2448);padding:32px 36px;text-align:center;">
        <h1 style="color:#fff;font-size:22px;margin:0;letter-spacing:0.04em;">AXON</h1>
        <p style="color:#4a6080;font-size:11px;margin:4px 0 0;letter-spacing:0.08em;">REQUIREMENT &amp; TRACKING SYSTEM</p>
      </div>
      <div style="padding:36px;">
        <p style="font-size:15px;color:#0f172a;margin:0 0 12px;">Hi <strong>{name}</strong>,</p>
        <p style="font-size:14px;color:#334155;margin:0 0 24px;line-height:1.6;">
          Your Axon WBS account has been created. Use the credentials below to log in.
        </p>
        <div style="background:#f1f5f9;border-radius:8px;padding:16px 20px;margin-bottom:24px;">
          <p style="margin:0 0 8px;font-size:13px;color:#334155;"><strong>Email:</strong> {to}</p>
          <p style="margin:0;font-size:13px;color:#334155;"><strong>Temporary Password:</strong>
            <code style="background:#e2e8f0;padding:2px 8px;border-radius:4px;font-size:13px;">{temp_password}</code>
          </p>
        </div>
        <div style="text-align:center;margin:28px 0;">
          <a href="{app_url}"
             style="display:inline-block;background:linear-gradient(135deg,#1d6ec6,#0d3e7a);
                    color:#fff;font-size:15px;font-weight:700;padding:14px 32px;
                    border-radius:10px;text-decoration:none;letter-spacing:0.01em;">
            Log In to Axon WBS
          </a>
        </div>
        <div style="background:#fef9ec;border:1px solid #fde68a;border-radius:8px;padding:12px 14px;margin-bottom:24px;">
          <p style="font-size:12px;color:#92400e;margin:0;">
            <strong>Please reset your password</strong> after your first login.
            Use the "Forgot Password" link on the login page to set a new secure password.
          </p>
        </div>
        <p style="font-size:13px;color:#94a3b8;margin:0;">Regards,<br>
          <strong style="color:#64748b;">Axon WBS Team</strong><br>
          <span style="font-size:11px;">by Connectome</span>
        </p>
      </div>
    </div>
    """
    return send_email(to, subject, body)


def send_role_change_email(to: str, name: str, old_role: str, new_role: str, app_url: str):
    subject = "Your Axon WBS Role Has Been Updated"
    body = f"""
    <div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;background:#f8fafc;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
      <div style="background:linear-gradient(135deg,#091525,#0f2448);padding:32px 36px;text-align:center;">
        <h1 style="color:#fff;font-size:22px;margin:0;letter-spacing:0.04em;">AXON</h1>
        <p style="color:#4a6080;font-size:11px;margin:4px 0 0;letter-spacing:0.08em;">REQUIREMENT &amp; TRACKING SYSTEM</p>
      </div>
      <div style="padding:36px;">
        <p style="font-size:15px;color:#0f172a;margin:0 0 12px;">Hi <strong>{name}</strong>,</p>
        <p style="font-size:14px;color:#334155;margin:0 0 24px;line-height:1.6;">
          Your role in <strong>Axon WBS</strong> has been updated by an administrator.
        </p>
        <div style="background:#f1f5f9;border-radius:8px;padding:16px 20px;margin-bottom:24px;">
          <p style="margin:0 0 8px;font-size:13px;color:#334155;">
            <strong>Previous Role:</strong>
            <span style="background:#e2e8f0;padding:2px 10px;border-radius:4px;margin-left:6px;">{old_role}</span>
          </p>
          <p style="margin:0;font-size:13px;color:#334155;">
            <strong>New Role:</strong>
            <span style="background:#dbeafe;color:#1e40af;padding:2px 10px;border-radius:4px;margin-left:6px;font-weight:600;">{new_role}</span>
          </p>
        </div>
        <p style="font-size:13px;color:#475569;margin:0 0 24px;line-height:1.6;">
          Your access permissions have been updated accordingly. If you have any questions, please contact your administrator.
        </p>
        <div style="text-align:center;margin:28px 0;">
          <a href="{app_url}"
             style="display:inline-block;background:linear-gradient(135deg,#1d6ec6,#0d3e7a);
                    color:#fff;font-size:15px;font-weight:700;padding:14px 32px;
                    border-radius:10px;text-decoration:none;letter-spacing:0.01em;">
            Open Axon WBS
          </a>
        </div>
        <p style="font-size:13px;color:#94a3b8;margin:0;">Regards,<br>
          <strong style="color:#64748b;">Axon WBS Team</strong><br>
          <span style="font-size:11px;">by Connectome</span>
        </p>
      </div>
    </div>
    """
    return send_email(to, subject, body)


def send_task_deletion_email(to: str, name: str, task_title: str, deleted_by: str, app_url: str):
    subject = f"Task Deleted: {task_title}"
    body = f"""
    <div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;background:#f8fafc;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
      <div style="background:linear-gradient(135deg,#091525,#0f2448);padding:32px 36px;text-align:center;">
        <h1 style="color:#fff;font-size:22px;margin:0;letter-spacing:0.04em;">AXON</h1>
        <p style="color:#4a6080;font-size:11px;margin:4px 0 0;letter-spacing:0.08em;">REQUIREMENT &amp; TRACKING SYSTEM</p>
      </div>
      <div style="padding:36px;">
        <p style="font-size:15px;color:#0f172a;margin:0 0 12px;">Hi <strong>{name}</strong>,</p>
        <p style="font-size:14px;color:#334155;margin:0 0 24px;line-height:1.6;">
          A task assigned to you has been <strong style="color:#dc2626;">deleted</strong> by <strong>{deleted_by}</strong>.
        </p>
        <div style="background:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:16px 20px;margin-bottom:24px;">
          <p style="margin:0;font-size:14px;color:#7f1d1d;">
            <strong>Deleted Task:</strong>
            <span style="display:block;margin-top:6px;font-size:15px;color:#991b1b;">{task_title}</span>
          </p>
        </div>
        <p style="font-size:13px;color:#475569;margin:0 0 24px;line-height:1.6;">
          If you believe this was a mistake, please contact <strong>{deleted_by}</strong> or your administrator.
        </p>
        <div style="text-align:center;margin:28px 0;">
          <a href="{app_url}"
             style="display:inline-block;background:linear-gradient(135deg,#1d6ec6,#0d3e7a);
                    color:#fff;font-size:15px;font-weight:700;padding:14px 32px;
                    border-radius:10px;text-decoration:none;letter-spacing:0.01em;">
            Open Axon WBS
          </a>
        </div>
        <p style="font-size:13px;color:#94a3b8;margin:0;">Regards,<br>
          <strong style="color:#64748b;">Axon WBS Team</strong><br>
          <span style="font-size:11px;">by Connectome</span>
        </p>
      </div>
    </div>
    """
    return send_email(to, subject, body)


def send_mailbox_email(
    to_list: list,
    subject: str,
    body: str,
    attachment_b64: str,
    attachment_name: str,
) -> bool:
    """Send a single Brevo call to multiple recipients with an Excel attachment."""
    if not settings.MAIL_ENABLED:
        logger.info(f"[EMAIL DISABLED] Mailbox email to: {to_list}")
        return False
    if not settings.BREVO_API_KEY:
        logger.error("BREVO_API_KEY is not set — mailbox email not sent")
        return False
    clean_recipients = [e.strip() for e in to_list if e and e.strip()]
    if not clean_recipients:
        logger.error("send_mailbox_email: no valid recipients after stripping whitespace — email not sent")
        return False
    try:
        payload = _json.dumps({
            "sender": {"name": "Axon WBS", "email": settings.MAIL_FROM},
            "to": [{"email": e} for e in clean_recipients],
            "subject": subject,
            "htmlContent": body,
            "attachment": [{"content": attachment_b64, "name": attachment_name}]
        }).encode("utf-8")
        req = _urllib.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={
                "api-key": settings.BREVO_API_KEY,
                "Content-Type": "application/json"
            }
        )
        with _urllib.urlopen(req, timeout=30) as resp:
            logger.info(f"Mailbox email sent to {to_list} (HTTP {resp.status})")
        return True
    except _urllib_error.HTTPError as http_err:
        err_body = http_err.read().decode("utf-8", errors="replace")
        logger.error(f"Mailbox email failed: HTTP {http_err.code} — {err_body}")
        return False
    except Exception as e:
        logger.error(f"Mailbox email failed: {e}")
        return False


def send_report_email(
    to: str,
    report_name: str,
    period: str,
    employee_name: str,
    sender_name: str,
    xlsx_bytes: bytes,
    filename: str,
    note: str = None,
) -> bool:
    """Send an Individual Time Report as a rich HTML email with an xlsx attachment.

    Uses Brevo's attachment API (base64-encoded content).
    """
    import base64 as _b64
    attachment_b64 = _b64.b64encode(xlsx_bytes).decode("ascii")

    note_block = ""
    if note:
        note_block = f"""
        <div style="background:#f0f9ff;border-left:4px solid #0ea5e9;border-radius:0 8px 8px 0;
                    padding:14px 18px;margin-bottom:24px;">
          <p style="font-size:13px;color:#0369a1;margin:0 0 4px;font-weight:600;">Message from {sender_name}:</p>
          <p style="font-size:13px;color:#0c4a6e;margin:0;line-height:1.6;">{note}</p>
        </div>"""

    subject = f"[Axon WBS] {report_name} — {period}"
    body = f"""
    <div style="font-family:Arial,sans-serif;max-width:580px;margin:0 auto;background:#f8fafc;
                border-radius:14px;overflow:hidden;border:1px solid #e2e8f0;">

      <!-- Header -->
      <div style="background:linear-gradient(135deg,#091525,#0f2448);padding:28px 36px;">
        <table cellpadding="0" cellspacing="0" style="width:100%;">
          <tr>
            <td>
              <h1 style="color:#fff;font-size:20px;margin:0;letter-spacing:0.04em;">AXON</h1>
              <p style="color:#4a6080;font-size:10px;margin:3px 0 0;letter-spacing:0.08em;">
                REQUIREMENT &amp; TRACKING SYSTEM
              </p>
            </td>
            <td style="text-align:right;">
              <span style="display:inline-block;background:rgba(255,255,255,0.1);color:#a0c4f8;
                           font-size:11px;padding:4px 12px;border-radius:20px;border:1px solid rgba(255,255,255,0.15);">
                Time Report
              </span>
            </td>
          </tr>
        </table>
      </div>

      <!-- Body -->
      <div style="padding:32px 36px;">
        <h2 style="color:#0f172a;font-size:17px;margin:0 0 6px;">{report_name}</h2>
        <p style="color:#64748b;font-size:13px;margin:0 0 24px;">Sent by <strong>{sender_name}</strong> via Axon WBS</p>

        <!-- Meta card -->
        <div style="background:#fff;border:1px solid #e2e8f0;border-radius:10px;
                    padding:16px 20px;margin-bottom:24px;">
          <table cellpadding="0" cellspacing="0" style="width:100%;font-size:13px;color:#334155;">
            <tr>
              <td style="padding:5px 0;"><strong>Employee</strong></td>
              <td style="padding:5px 0;color:#1e40af;">{employee_name or "All Employees"}</td>
            </tr>
            <tr>
              <td style="padding:5px 0;"><strong>Period</strong></td>
              <td style="padding:5px 0;">{period}</td>
            </tr>
            <tr>
              <td style="padding:5px 0;"><strong>Report</strong></td>
              <td style="padding:5px 0;">{filename}</td>
            </tr>
          </table>
        </div>

        {note_block}

        <!-- Colour legend -->
        <div style="background:#fff;border:1px solid #e2e8f0;border-radius:10px;
                    padding:16px 20px;margin-bottom:24px;">
          <p style="font-size:12px;font-weight:600;color:#475569;margin:0 0 10px;
                    text-transform:uppercase;letter-spacing:0.05em;">Colour Guide</p>
          <table cellpadding="0" cellspacing="0">
            {"".join(
              f'<tr><td style="width:14px;height:14px;background:#{hx};border-radius:3px;border:1px solid #ddd;"></td>'
              f'<td style="font-size:12px;color:#475569;padding:2px 10px 2px 8px;">{lbl}</td></tr>'
              for lbl, hx in [
                ("Billable",         "E2EFDA"),("Non-Billable","FCE4D6"),("Training","DAE8FC"),
                ("No Work / R&D",    "F2F2F2"),("Holiday",     "FFF2CC"),("Leave",   "EDD9F7"),
                ("Hours &lt; 7h/day","FFCCCC"),("Hours ≥ 7h/day","C6EFCE"),
              ]
            )}
          </table>
        </div>

        <p style="font-size:13px;color:#475569;line-height:1.6;margin:0 0 24px;">
          Please find the detailed <strong>{report_name}</strong> attached as an Excel file.
          The workbook contains a <em>Summary</em> sheet with totals by work type and a
          <em>Time Log</em> sheet with colour-coded day-by-day entries.
        </p>

        <div style="background:#fef9ec;border:1px solid #fde68a;border-radius:8px;
                    padding:12px 16px;margin-bottom:28px;">
          <p style="font-size:12px;color:#92400e;margin:0;">
            This report is generated from live Axon WBS data and is intended for internal
            use only. Please do not forward without authorisation.
          </p>
        </div>
      </div>

      <!-- Footer -->
      <div style="background:#f1f5f9;padding:16px 36px;border-top:1px solid #e2e8f0;">
        <p style="font-size:11px;color:#94a3b8;margin:0;text-align:center;">
          Axon WBS · by Connectome &nbsp;|&nbsp;
          This email was automatically generated — please do not reply.
        </p>
      </div>
    </div>
    """

    if not settings.MAIL_ENABLED:
        logger.info(f"[EMAIL DISABLED] Report email to: {to} | {subject}")
        return False
    if not settings.BREVO_API_KEY:
        logger.error("BREVO_API_KEY is not set — report email not sent")
        return False
    to = (to or "").strip()
    if not to:
        logger.error("send_report_email: recipient is empty")
        return False
    try:
        payload = _json.dumps({
            "sender": {"name": "Axon WBS", "email": settings.MAIL_FROM},
            "to": [{"email": to}],
            "subject": subject,
            "htmlContent": body,
            "attachment": [{"content": attachment_b64, "name": filename}],
        }).encode("utf-8")
        req = _urllib.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={
                "api-key": settings.BREVO_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        with _urllib.urlopen(req, timeout=30) as resp:
            logger.info(f"Report email sent to {to}: {subject!r} (HTTP {resp.status})")
        return True
    except _urllib_error.HTTPError as http_err:
        err_body = http_err.read().decode("utf-8", errors="replace")
        logger.error(f"Report email failed to {to!r}: HTTP {http_err.code} — {err_body}")
        return False
    except Exception as e:
        logger.error(f"Report email failed to {to!r}: {type(e).__name__}: {e}")
        return False


def send_mailbox_link_email(
    to_list: list,
    subject: str,
    body: str,
) -> bool:
    """Send milestone email to multiple recipients with NO attachment.

    The Excel report is uploaded to Cloudinary first and a download link
    is embedded in `body` by the caller. This works on Brevo Free plan
    (Brevo blocks attachments on Free; link-based emails are fine).
    """
    if not settings.MAIL_ENABLED:
        logger.info(f"[EMAIL DISABLED] Mailbox link email to: {to_list}")
        return False
    if not settings.BREVO_API_KEY:
        logger.error("BREVO_API_KEY is not set — mailbox link email not sent")
        return False
    clean_recipients = [e.strip() for e in to_list if e and e.strip()]
    if not clean_recipients:
        logger.error("send_mailbox_link_email: no valid recipients after stripping — email not sent")
        return False
    try:
        payload = _json.dumps({
            "sender": {"name": "Axon WBS", "email": settings.MAIL_FROM},
            "to": [{"email": e} for e in clean_recipients],
            "subject": subject,
            "htmlContent": body,
        }).encode("utf-8")
        req = _urllib.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={
                "api-key": settings.BREVO_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )
        with _urllib.urlopen(req, timeout=30) as resp:
            logger.info(f"Mailbox link email sent to {to_list} (HTTP {resp.status})")
        return True
    except _urllib_error.HTTPError as http_err:
        err_body = http_err.read().decode("utf-8", errors="replace")
        logger.error(f"Mailbox link email failed: HTTP {http_err.code} — {err_body}")
        return False
    except Exception as e:
        logger.error(f"Mailbox link email failed: {e}")
        return False


