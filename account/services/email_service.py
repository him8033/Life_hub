from django.core.mail import EmailMessage
from django.conf import settings
import os
import re


class EmailService:
    """
    Email sending service with dynamic template support and async-ready design.
    Uses database-driven EmailTemplate records when available, falling back
    gracefully to built-in templates if none exist or are deactivated.
    """

    @staticmethod
    def _parse_email_list(value):
        """Parse comma-separated or list of email addresses."""
        if not value:
            return None
        if isinstance(value, str):
            emails = [e.strip() for e in value.split(",") if e.strip()]
            return emails if emails else None
        if isinstance(value, (list, tuple)):
            emails = [str(e).strip() for e in value if str(e).strip()]
            return emails if emails else None
        return None

    @staticmethod
    def render_template(template_str, context):
        """
        Render a template string by replacing {{variable_name}} placeholders with values
        from the context dictionary.
        """
        if not template_str:
            return ""
        context = dict(context or {})
        context.setdefault("app_name", "Life Hub")

        def replacer(match):
            key = match.group(1).strip()
            val = context.get(key)
            return str(val) if val is not None else ""

        return re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", replacer, template_str)

    @classmethod
    def get_template(cls, slug):
        """
        Safely fetch an active EmailTemplate by its unique slug.
        """
        try:
            from account.models import EmailTemplate
            return EmailTemplate.objects.filter(slug=slug, is_active=True).first()
        except Exception as e:
            print(f"Error fetching email template for slug '{slug}': {e}")
            return None

    @staticmethod
    def send_email(subject, body, to_email, from_email=None, cc=None, bcc=None, reply_to=None):
        """
        Send an email message.

        Args:
            subject: Email subject
            body: Email body (HTML supported)
            to_email: Recipient email address (str or list)
            from_email: Sender email (defaults to EMAIL_FROM)
            cc: Optional CC addresses (comma-separated string or list)
            bcc: Optional BCC addresses (comma-separated string or list)
            reply_to: Optional Reply-To addresses (comma-separated string or list)

        Returns:
            bool: True if email sent successfully, False otherwise
        """
        try:
            from_email = (
                from_email
                or os.environ.get("EMAIL_FROM")
                or getattr(settings, "DEFAULT_FROM_EMAIL", None)
                or getattr(settings, "EMAIL_HOST_USER", None)
            )

            if isinstance(to_email, str):
                to_list = [to_email]
            else:
                to_list = list(to_email)

            cc_list = EmailService._parse_email_list(cc)
            bcc_list = EmailService._parse_email_list(bcc)
            reply_to_list = EmailService._parse_email_list(reply_to)

            email = EmailMessage(
                subject=subject,
                body=body,
                from_email=from_email,
                to=to_list,
                bcc=bcc_list,
                cc=cc_list,
                reply_to=reply_to_list,
            )
            email.content_subtype = "html"
            email.send(fail_silently=False)
            return True
        except Exception as e:
            print(f"Email sending failed: {e}")
            return False

    @classmethod
    def send_templated_email(cls, slug, to_email, context, default_subject=None, default_body=None):
        """
        Try sending via dynamic EmailTemplate; fall back to default subject & body if unavailable.
        """
        template = cls.get_template(slug)
        if template:
            subject = cls.render_template(template.subject, context)
            body = cls.render_template(template.body, context)
            from_email = template.from_email or None
            cc = template.cc or None
            bcc = template.bcc or None
            reply_to = template.reply_to or None

            return cls.send_email(
                subject=subject,
                body=body,
                to_email=to_email,
                from_email=from_email,
                cc=cc,
                bcc=bcc,
                reply_to=reply_to,
            )

        if default_subject and default_body:
            return cls.send_email(
                subject=default_subject,
                body=default_body,
                to_email=to_email,
            )

        return False

    @staticmethod
    def send_otp_email(to_email, otp_code, purpose, expiry_minutes, user_name=None):
        """
        Send OTP email using dynamic template for purpose (or fallback to built-in).
        """
        context = {
            "to_email": to_email,
            "user_name": user_name or to_email.split("@")[0],
            "otp_code": otp_code,
            "expiry_minutes": expiry_minutes,
            "purpose": purpose,
            "app_name": "Life Hub",
        }

        default_subject = f"Your {purpose.replace('_', ' ').title()} Code"
        default_body = f"""
        <h2>Your Verification Code</h2>
        <p>Your verification code is:</p>
        <h1 style="font-size: 32px; letter-spacing: 5px; color: #333;">{otp_code}</h1>
        <p>This code will expire in {expiry_minutes} minutes.</p>
        <p>If you didn't request this code, please ignore this email.</p>
        """

        return EmailService.send_templated_email(
            slug=purpose,
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )

    @staticmethod
    def send_verification_email(to_email, user_name, verification_link):
        """
        Send email verification link.
        """
        context = {
            "to_email": to_email,
            "user_name": user_name,
            "verification_link": verification_link,
            "app_name": "Life Hub",
        }

        default_subject = "Verify Your Email Address"
        default_body = f"""
        <h2>Welcome to Life Hub!</h2>
        <p>Hello {user_name},</p>
        <p>Please verify your email address by clicking the link below:</p>
        <p><a href="{verification_link}" style="background-color: #4CAF50; color: white; padding: 10px 20px; text-decoration: none; border-radius: 5px;">Verify Email</a></p>
        <p>If you didn't create an account, please ignore this email.</p>
        """

        return EmailService.send_templated_email(
            slug="verification_email",
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )

    @staticmethod
    def send_password_reset_email(to_email, user_name, reset_link):
        """
        Send password reset email link.
        """
        context = {
            "to_email": to_email,
            "user_name": user_name,
            "reset_link": reset_link,
            "app_name": "Life Hub",
        }

        default_subject = "Reset Your Password"
        default_body = f"""
        <h2>Password Reset Request</h2>
        <p>Hello {user_name},</p>
        <p>We received a request to reset your password. Click the link below to reset it:</p>
        <p><a href="{reset_link}" style="background-color: #4CAF50; color: white; padding: 10px 20px; text-decoration: none; border-radius: 5px;">Reset Password</a></p>
        <p>This link will expire in 15 minutes.</p>
        <p>If you didn't request this, please ignore this email.</p>
        """

        return EmailService.send_templated_email(
            slug="password_reset_email",
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )

    @staticmethod
    def send_welcome_email(to_email, user_name):
        """
        Send welcome email after successful registration.
        """
        context = {
            "to_email": to_email,
            "user_name": user_name,
            "app_name": "Life Hub",
        }

        default_subject = "Welcome to Life Hub!"
        default_body = f"""
        <h2>Welcome to Life Hub!</h2>
        <p>Hello {user_name},</p>
        <p>Your account has been successfully created. Welcome to our community!</p>
        <p>You can now access all the features of Life Hub.</p>
        <p>If you have any questions, feel free to contact our support team.</p>
        """

        return EmailService.send_templated_email(
            slug="welcome_email",
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )

    @staticmethod
    def send_admin_welcome_email(to_email, user_name, password):
        """
        Send welcome email for admin-created users with generated password.
        """
        context = {
            "to_email": to_email,
            "user_name": user_name,
            "password": password,
            "app_name": "Life Hub",
        }

        default_subject = "Welcome to Life Hub - Your Account Details"
        default_body = f"""
        <h2>Welcome to Life Hub!</h2>
        <p>Hello {user_name},</p>
        <p>Your account has been successfully created by an administrator. Welcome to our community!</p>
        
        <h3>Your Login Details:</h3>
        <p><strong>Email:</strong> {to_email}</p>
        <p><strong>Password:</strong> {password}</p>
        
        <div style="background-color: #fff3cd; border-left: 4px solid #ffc107; padding: 15px; margin: 20px 0;">
            <p style="margin: 0; color: #856404;"><strong>⚠️ Important Security Notice:</strong></p>
            <p style="margin: 10px 0 0 0; color: #856404;">This is your temporary password. For your security, please change your password immediately after your first login.</p>
        </div>
        
        <p>You can now access all the features of Life Hub.</p>
        <p>If you have any questions, feel free to contact our support team.</p>
        """

        return EmailService.send_templated_email(
            slug="admin_user_welcome",
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )

    @staticmethod
    def send_user_edit_email(to_email, changes, admin_email=None, user_name=None):
        """
        Send user profile update notification.
        """
        changed_by = admin_email or "Administrator"
        if changes:
            changes_html = "".join(f"<li>{change}</li>" for change in changes)
        else:
            changes_html = "<li>Account information updated</li>"

        context = {
            "to_email": to_email,
            "user_name": user_name or to_email.split("@")[0],
            "changed_by": changed_by,
            "changes_html": changes_html,
            "app_name": "Life Hub",
        }

        default_subject = "Your Account Information Has Been Updated"
        default_body = f"""
        <h2>Account Update Notification</h2>
        <p>Hello,</p>
        <p>An administrator has updated your account information.</p>
        <p><strong>Changes:</strong></p>
        <ul>
            {changes_html}
        </ul>
        <p><strong>Changed By:</strong> {changed_by}</p>
        <p>If you did not expect these changes or believe this was done incorrectly, please contact our support team.</p>
        """

        return EmailService.send_templated_email(
            slug="user_edit_notification",
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )

    @staticmethod
    def send_status_change_email(to_email, old_status, new_status, reason="", admin_email=None, user_name=None):
        """
        Send account status update notification.
        """
        changed_by = admin_email or "Administrator"
        old_status_text = old_status or "Not Set"
        new_status_text = new_status or "Not Set"
        reason_text = reason or "No reason provided"

        context = {
            "to_email": to_email,
            "user_name": user_name or to_email.split("@")[0],
            "old_status": old_status_text,
            "new_status": new_status_text,
            "reason": reason_text,
            "changed_by": changed_by,
            "app_name": "Life Hub",
        }

        default_subject = "Your Account Status Has Been Updated"
        default_body = f"""
        <h2>Account Status Updated</h2>
        <p>Hello,</p>
        <p>Your account status has been updated by an administrator.</p>
        <p><strong>Previous Status:</strong> {old_status_text}</p>
        <p><strong>New Status:</strong> {new_status_text}</p>
        <p><strong>Reason:</strong> {reason_text}</p>
        <p><strong>Changed By:</strong> {changed_by}</p>
        <p>If you have any questions about this change, please contact our support team.</p>
        """

        return EmailService.send_templated_email(
            slug="status_change_notification",
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )

    @staticmethod
    def send_delete_email(to_email, reason, admin_email, user_name=None):
        """
        Send account deletion notification.
        """
        changed_by = admin_email or "Administrator"
        reason_text = reason or "No reason provided"

        context = {
            "to_email": to_email,
            "user_name": user_name or to_email.split("@")[0],
            "reason": reason_text,
            "changed_by": changed_by,
            "app_name": "Life Hub",
        }

        default_subject = "Your Account Has Been Deleted"
        default_body = f"""
        <h2>Account Deletion Notification</h2>
        <p>Your account has been deleted by an administrator.</p>
        <p><strong>Reason:</strong> {reason_text}</p>
        <p>If you believe this is an error, please contact support immediately.</p>
        <p><strong>Changed By:</strong> {changed_by}</p>
        """

        return EmailService.send_templated_email(
            slug="account_delete_notification",
            to_email=to_email,
            context=context,
            default_subject=default_subject,
            default_body=default_body,
        )
