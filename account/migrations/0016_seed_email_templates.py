from django.db import migrations
from life_hub.utils import generate_ulid_with_prefix


def seed_email_templates(apps, schema_editor):
    EmailTemplate = apps.get_model('account', 'EmailTemplate')
    Permission = apps.get_model('account', 'Permission')
    Role = apps.get_model('account', 'Role')
    RolePermission = apps.get_model('account', 'RolePermission')

    # 1. Seed RBAC permissions
    permissions_data = [
        ("emailtemplate.create", "Create Email Template", "emailtemplate", "Create new email templates"),
        ("emailtemplate.list", "List Email Templates", "emailtemplate", "List all email templates"),
        ("emailtemplate.view", "View Email Template", "emailtemplate", "View detailed email template information"),
        ("emailtemplate.edit", "Edit Email Template", "emailtemplate", "Edit email template body, subject, and headers"),
        ("emailtemplate.delete", "Delete Email Template", "emailtemplate", "Delete email templates"),
    ]

    admin_role = Role.objects.filter(slug='admin').first()

    for slug, name, module, description in permissions_data:
        perm, _ = Permission.objects.get_or_create(
            slug=slug,
            defaults={
                'permission_id': generate_ulid_with_prefix('perm'),
                'name': name,
                'module': module,
                'description': description,
                'is_active': True,
            }
        )
        if admin_role:
            RolePermission.objects.get_or_create(
                role=admin_role,
                permission=perm,
                defaults={
                    'rolepermission_id': generate_ulid_with_prefix('rp')
                }
            )

    # 2. Seed Default Email Templates
    templates = [
        {
            "name": "Email Verification OTP",
            "slug": "email_verification",
            "subject": "Your Email Verification Code - {{app_name}}",
            "body": """<h2>Your Verification Code</h2>
<p>Hello {{user_name}},</p>
<p>Your verification code is:</p>
<h1 style="font-size: 32px; letter-spacing: 5px; color: #4F46E5;">{{otp_code}}</h1>
<p>This code will expire in {{expiry_minutes}} minutes.</p>
<p>If you didn't request this code, please ignore this email.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Triggered when user registers or requests email verification OTP.",
            "variables": ["user_name", "otp_code", "expiry_minutes", "app_name", "to_email"],
        },
        {
            "name": "Password Reset OTP",
            "slug": "forgot_password",
            "subject": "Your Password Reset Code - {{app_name}}",
            "body": """<h2>Password Reset Request</h2>
<p>Hello {{user_name}},</p>
<p>We received a request to reset your password. Your verification code is:</p>
<h1 style="font-size: 32px; letter-spacing: 5px; color: #4F46E5;">{{otp_code}}</h1>
<p>This code will expire in {{expiry_minutes}} minutes.</p>
<p>If you didn't request a password reset, please secure your account immediately.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Triggered when a user initiates forgot password with OTP.",
            "variables": ["user_name", "otp_code", "expiry_minutes", "app_name", "to_email"],
        },
        {
            "name": "Login Verification OTP",
            "slug": "login",
            "subject": "Your Login Verification Code - {{app_name}}",
            "body": """<h2>Login Verification Code</h2>
<p>Hello {{user_name}},</p>
<p>Your two-factor authentication code for logging in is:</p>
<h1 style="font-size: 32px; letter-spacing: 5px; color: #4F46E5;">{{otp_code}}</h1>
<p>This code will expire in {{expiry_minutes}} minutes.</p>
<p>If you did not attempt to log in, please secure your account right away.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Triggered when two-factor OTP login is requested.",
            "variables": ["user_name", "otp_code", "expiry_minutes", "app_name", "to_email"],
        },
        {
            "name": "Email Verification Link",
            "slug": "verification_email",
            "subject": "Verify Your Email Address - {{app_name}}",
            "body": """<h2>Welcome to {{app_name}}!</h2>
<p>Hello {{user_name}},</p>
<p>Please verify your email address by clicking the button below:</p>
<p><a href="{{verification_link}}" style="background-color: #4CAF50; color: white; padding: 10px 20px; text-decoration: none; border-radius: 5px; display: inline-block;">Verify Email</a></p>
<p>If you didn't create an account, please ignore this email.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Triggered when email verification link is sent.",
            "variables": ["user_name", "verification_link", "app_name", "to_email"],
        },
        {
            "name": "Password Reset Link",
            "slug": "password_reset_email",
            "subject": "Reset Your Password - {{app_name}}",
            "body": """<h2>Password Reset Request</h2>
<p>Hello {{user_name}},</p>
<p>We received a request to reset your password. Click the button below to reset it:</p>
<p><a href="{{reset_link}}" style="background-color: #4CAF50; color: white; padding: 10px 20px; text-decoration: none; border-radius: 5px; display: inline-block;">Reset Password</a></p>
<p>This link will expire in 15 minutes.</p>
<p>If you didn't request this, please ignore this email.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Triggered when user requests link-based password reset.",
            "variables": ["user_name", "reset_link", "app_name", "to_email"],
        },
        {
            "name": "Welcome Email",
            "slug": "welcome_email",
            "subject": "Welcome to {{app_name}}!",
            "body": """<h2>Welcome to {{app_name}}!</h2>
<p>Hello {{user_name}},</p>
<p>Your account has been successfully created. Welcome to our community!</p>
<p>You can now access all the features of {{app_name}}.</p>
<p>If you have any questions, feel free to contact our support team.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Sent to user upon successful account registration.",
            "variables": ["user_name", "app_name", "to_email"],
        },
        {
            "name": "Admin Created User Welcome",
            "slug": "admin_user_welcome",
            "subject": "Welcome to {{app_name}} - Your Account Details",
            "body": """<h2>Welcome to {{app_name}}!</h2>
<p>Hello {{user_name}},</p>
<p>Your account has been successfully created by an administrator. Welcome to our community!</p>

<h3>Your Login Details:</h3>
<p><strong>Email:</strong> {{to_email}}</p>
<p><strong>Password:</strong> {{password}}</p>

<div style="background-color: #fff3cd; border-left: 4px solid #ffc107; padding: 15px; margin: 20px 0;">
    <p style="margin: 0; color: #856404;"><strong>⚠️ Important Security Notice:</strong></p>
    <p style="margin: 10px 0 0 0; color: #856404;">This is your temporary password. For your security, please change your password immediately after your first login.</p>
</div>

<p>You can now access all features of {{app_name}}.</p>
<p>If you have any questions, feel free to contact our support team.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Sent when an administrator manually creates a user with a generated password.",
            "variables": ["user_name", "to_email", "password", "app_name"],
        },
        {
            "name": "User Profile Updated Notification",
            "slug": "user_edit_notification",
            "subject": "Your Account Information Has Been Updated - {{app_name}}",
            "body": """<h2>Account Update Notification</h2>
<p>Hello {{user_name}},</p>
<p>An administrator has updated your account information.</p>
<p><strong>Changes:</strong></p>
<ul>
    {{changes_html}}
</ul>
<p><strong>Changed By:</strong> {{changed_by}}</p>
<p>If you did not expect these changes or believe this was done incorrectly, please contact our support team.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Sent when admin updates user profile details.",
            "variables": ["user_name", "changes_html", "changed_by", "app_name", "to_email"],
        },
        {
            "name": "Account Status Change Notification",
            "slug": "status_change_notification",
            "subject": "Your Account Status Has Been Updated - {{app_name}}",
            "body": """<h2>Account Status Updated</h2>
<p>Hello {{user_name}},</p>
<p>Your account status has been updated by an administrator.</p>
<p><strong>Previous Status:</strong> {{old_status}}</p>
<p><strong>New Status:</strong> {{new_status}}</p>
<p><strong>Reason:</strong> {{reason}}</p>
<p><strong>Changed By:</strong> {{changed_by}}</p>
<p>If you have any questions about this change, please contact our support team.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Sent when admin alters user account status (e.g. active, suspended, blocked).",
            "variables": ["user_name", "old_status", "new_status", "reason", "changed_by", "app_name", "to_email"],
        },
        {
            "name": "Account Deletion Notification",
            "slug": "account_delete_notification",
            "subject": "Your Account Has Been Deleted - {{app_name}}",
            "body": """<h2>Account Deletion Notification</h2>
<p>Hello {{user_name}},</p>
<p>Your account has been deleted by an administrator.</p>
<p><strong>Reason:</strong> {{reason}}</p>
<p><strong>Changed By:</strong> {{changed_by}}</p>
<p>If you believe this is an error, please contact support immediately.</p>
<br>
<p>Best regards,<br>{{app_name}} Team</p>""",
            "description": "Sent when an administrator permanently deletes a user account.",
            "variables": ["user_name", "reason", "changed_by", "app_name", "to_email"],
        },
    ]

    for item in templates:
        EmailTemplate.objects.get_or_create(
            slug=item["slug"],
            defaults={
                "emailtemplate_id": generate_ulid_with_prefix("emt"),
                "name": item["name"],
                "subject": item["subject"],
                "body": item["body"],
                "description": item["description"],
                "variables": item["variables"],
                "is_active": True,
            }
        )


def rollback_email_templates(apps, schema_editor):
    EmailTemplate = apps.get_model('account', 'EmailTemplate')
    Permission = apps.get_model('account', 'Permission')
    EmailTemplate.objects.all().delete()
    Permission.objects.filter(module='emailtemplate').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('account', '0015_emailtemplate'),
    ]

    operations = [
        migrations.RunPython(seed_email_templates, rollback_email_templates),
    ]
