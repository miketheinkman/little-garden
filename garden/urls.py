from django.contrib.auth.views import LoginView, LogoutView
from django.contrib.auth import views as auth
from django.urls import path
from django.views.generic import TemplateView
from pilot import coview, devices, public_guides, views
from pilot.reviews import placement_reviews
from pilot.focus_views import focus_home, focus_week, skill_report, objective_details
from pilot.calendar import family_calendar
from pilot.planner import planner
from pilot.records import weekly_record
from pilot.dashboard import dashboard, reopen_feedback, technical_dashboard

urlpatterns = [
    path("", views.home, name="home"),
    path("manifest.webmanifest", devices.family_manifest, name="manifest"),
    path("welcome/", TemplateView.as_view(template_name="welcome.html"), name="welcome"),
    path("preview/tier-promotion/", TemplateView.as_view(template_name="tier_preview.html"), name="tier_preview"),
    path("curriculum/", public_guides.curriculum, name="curriculum"),
    path("how-it-works/", TemplateView.as_view(template_name="how_it_works.html"), name="how_it_works"),
    path("request-invite/", public_guides.request_invite, name="request_invite"),
    path("request-invite/received/", TemplateView.as_view(template_name="invite_received.html"), name="invite_received"),
    path("dashboard/invite-requests/", public_guides.invite_requests, name="invite_requests"),
    path("mission/", views.mission, name="mission"),
    path("signup/", views.signup, name="signup"),
    path("login/", LoginView.as_view(template_name="account.html"), name="login"),
    path("co-view/", coview.room, name="coview"),
    path("co-view/watch/", coview.watch, name="coview_watch"),
    path("co-view/share/<int:pk>/", coview.broadcast, name="coview_broadcast"),
    path("dashboard/", dashboard, name="dashboard"),
    path("dashboard/technical/", technical_dashboard, name="technical_dashboard"),
    path("feedback/<int:pk>/round/", views.feedback_round, name="feedback_round"),
    path("feedback/<int:pk>/reopen/", reopen_feedback, name="reopen_feedback"),
    path("feedback/preferences/", views.feedback_preferences, name="feedback_preferences"),
    path("feedback/", views.feedback_history, name="feedback_history"),
    path("account/email/", views.recovery_email, name="recovery_email"),
    path("password/reset/", auth.PasswordResetView.as_view(
        template_name="recovery.html", email_template_name="recovery_email.txt",
        subject_template_name="recovery_subject.txt",
        extra_context={"heading": "Reset your password", "button": "Request reset link"},
    ), name="password_reset"),
    path("password/requested/", auth.PasswordResetDoneView.as_view(
        template_name="recovery.html", extra_context={
            "heading": "Request received", "note": "If a parent account matches that address, a reset message will be prepared. On a local pilot without mail delivery, ask the host for the message."},
    ), name="password_reset_done"),
    path("password/choose/<uidb64>/<token>/", auth.PasswordResetConfirmView.as_view(
        template_name="recovery.html", extra_context={"heading": "Choose a new password", "button": "Save password"},
    ), name="password_reset_confirm"),
    path("password/updated/", auth.PasswordResetCompleteView.as_view(
        template_name="recovery.html", extra_context={"heading": "Password updated", "note": "Sign in with your new password."},
    ), name="password_reset_complete"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("children/<int:pk>/library/<slug:key>/preview/<int:step>/", views.preview, name="preview"),
    path("children/<int:pk>/library/", views.library, name="library"),
    path("children/<int:pk>/reviews/", placement_reviews, name="placement_reviews"),
    path("calendar/", family_calendar, name="family_calendar"),
    path("children/<int:pk>/planner/", planner, name="planner"),
    path("children/<int:pk>/record/", weekly_record, name="weekly_record"),
    path("children/<int:pk>/history/", views.assignment_history, name="assignment_history"),
    path("children/<int:pk>/focus/", focus_home, name="focus"),
    path("children/<int:pk>/focus/week/", focus_week, name="focus_week"),
    path("children/<int:pk>/skills/<slug:objective>/", objective_details, name="objective_details"),
    path("children/<int:pk>/skills/", skill_report, name="skill_report"),
    path("children/<int:pk>/devices/", devices.devices, name="devices"),
    path("children/add/", views.add_child, name="add_child"),
    path("children/<int:pk>/", views.manage, name="manage"),
    path("suggestions/start/", views.start_suggestion, name="start_suggestion"),
    path("play/<int:pk>/", views.play, name="play"),
]
