import re
import random
import uuid
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from .skills import direct_target
from .focus import compile_round, policy_for, token, read_token
from .forms import ParentSignupForm, RecoveryEmailForm
from .invitations import invited_signup
from django.db import connection, transaction
from django.core.paginator import Paginator
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_http_methods

from .models import Assignment, Learner, LessonFeedback, FeedbackEmailPreference

from .themes import THEMES, THEME_CHOICES, assignment_lesson, summary, themed_round
from .puzzles import parse_moves, simulate, hint
from .discovery import PATCH, discovery_round, letter_selection
from .assessment import evidence_method, submitted_response
from .attempts import populate_history, record_attempt
from .models import Purpose
from .assignments import active_lesson_keys, assign_lesson, queue_available, suggested_round, question_set
from .scheduling import release_due
from .paint import mixture_matches
from .table_games import table_answer
from .audio import lesson_clips
from .art import art_item, evaluate
from .coview import recent_response
from .models import FONT_CHOICES, SkillSample
from .progression import FIT_LABELS, Progress, item_score, record_tier
from .practice import CURRENT_LESSONS, CURRENT_VERSION, LESSONS, ORIGINALS, build_round, round_count


def mission(request):
    once, monthly = settings.STRIPE_LIVE_ONE_TIME_LINK, settings.STRIPE_LIVE_MONTHLY_LINK
    live = bool(once or monthly)
    if not live:
        once, monthly = settings.STRIPE_TEST_ONE_TIME_LINK, settings.STRIPE_TEST_MONTHLY_LINK
    prefix = "" if live else "test_"
    pattern = rf"https://(?:buy|donate)\.stripe\.com/{prefix}[A-Za-z0-9]+"
    links = [(label, url) for label, url in (("Give once", once), ("Give monthly", monthly))
             if once != monthly and re.fullmatch(pattern, url)]
    portal = settings.STRIPE_CUSTOMER_PORTAL_LINK
    if not re.fullmatch(r"https://billing\.stripe\.com/p/login/[A-Za-z0-9]+", portal):
        portal = ""
    return render(request, "mission.html", {"donation_links": links, "live_donations": live,
                                            "support_portal": portal})


CATALOG_FILTERS = ("category", "participation", "tier", "fit")
SCHEDULING_FIELDS = ("day", "calendar", "browse")


def selected_fields(request, names):
    return {name: request.GET[name] for name in names if request.GET.get(name)}


def puzzle_action(request, item, row=None):
    board = item["board"]
    moves = parse_moves(board, request.POST.get("moves", ""))
    if moves is None:
        return HttpResponseBadRequest("Reopen this puzzle to load its pieces.")
    action = request.POST["action"]
    if action == "run":
        return JsonResponse(simulate(board, moves))
    if row:
        flag = 1 if action == "hint" else 2
        Assignment.objects.filter(pk=row.pk, step=row.step, completed=None, removed_at=None).update(
            puzzle_help=F("puzzle_help").bitor(flag))
    return JsonResponse({"spot": hint(board, moves) if action == "hint" else None})


def lesson_response(request, lesson, item):
    if lesson.get("tool") == "dots":
        return request.POST.get("tool_state") == item["answer"], None
    if lesson.get("tool") == "sort":
        return request.POST.get("tool_state") == ",".join(str(p["bin"]) for p in item["pieces"]), None
    if lesson.get("tool") == "paint-mix":
        return mixture_matches(item, request.POST.get("tool_state", "")), None
    if lesson["kind"] in {"balance", "memory"}:
        return table_answer(item, request.POST.get("tool_state", "")), None
    if "board" in item:
        moves = parse_moves(item["board"], request.POST.get("moves", ""))
        return moves is not None and simulate(item["board"], moves)["success"], None
    if "shape" in item:
        pixels = request.POST.get("pixels", "")
        feedback = evaluate(lesson["kind"], item["mask"], pixels)
        if feedback is None:
            return False, None
        return True, {"pixels": pixels, "feedback": feedback, "mask": item["mask"], "kind": lesson["kind"]}
    submitted = request.POST.get("answer", "")
    if "carrots" in item and request.POST.get("shares"):
        shares = request.POST["shares"].split(",")
        allowed = [str(item["carrots"] // item["rabbits"])] * item["rabbits"]
        if shares not in (["0"] * item["rabbits"], allowed):
            return False, None
    if lesson.get("tool") == "shift":
        return submitted == item["answer"], None
    return submitted.casefold() in {answer.casefold() for answer in [item["answer"], *item.get("also_accept", [])]}, None


def success_result(lesson, final_step):
    if lesson["kind"] == "mouse" and not final_step:
        return "advance"
    return "finished" if lesson["kind"] in {"draw", "color", "mirror", "adult"} else "correct"


def answer_transition(request, destination, lesson, accepted=False, tier_gain=None, final_step=False):
    if request.headers.get("Accept") != "application/json":
        return redirect(destination)
    result = success_result(lesson, final_step) if accepted else "advance"
    return JsonResponse({"result": result, "next": destination, **({"tier_gain": tier_gain} if tier_gain else {})})


@never_cache
@require_http_methods(["GET", "POST"])
def signup(request):
    if settings.INVITE_ONLY_SIGNUP:
        return invited_signup(request)
    form = ParentSignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        request.session.flush()
        login(request, form.save())
        return redirect("home")
    return render(request, "account.html", {"form": form, "heading": "Create a parent account"})


@login_required
def recovery_email(request):
    form = RecoveryEmailForm(request.POST or None, initial={"email": request.user.email})
    if request.method == "POST" and form.is_valid():
        if request.user.check_password(form.cleaned_data["password"]):
            request.user.email = form.cleaned_data["email"]
            request.user.save(update_fields=["email"])
            return redirect("home")
        form.add_error("password", "Check your current password and try again.")
    return render(request, "recovery.html", {
        "form": form, "heading": "Recovery email", "button": "Save email",
    })


def home(request):
    if request.user.is_authenticated:
        learners = list(Learner.objects.filter(parent=request.user))
        for child in learners:
            release_due(child)
            child.queue = decorate(child.assignment_set.filter(completed=None, removed_at=None), child)
            progress = Progress(child)
            for row in child.queue:
                row.fit_label = progress.label(LESSONS[row.lesson])
                row.level = LESSONS[row.lesson]["level"]
            child.suggestions = [] if child.queue else progress.recommendations()
            active = {CURRENT_VERSION.get(row.lesson, row.lesson) for row in child.queue}
            child.checkins = [check for check in progress.checkins() if check["key"] not in active]
            child.charts = progress.charts()
            child.round_count = len(progress.recent)
            child.timeline = progress.timeline()
            child.record = decorate(child.assignment_set.filter(
                completed__gte=timezone.now()-timedelta(days=7)).order_by("-completed"))
        return render(request, "parent.html", {"learners": learners, "lessons": LESSONS, "theme_choices": THEME_CHOICES, "fonts": FONT_CHOICES})
    child = Learner.objects.filter(pk=request.session.get("child")).first()
    if child:
        release_due(child)
        queue = decorate(child.assignment_set.filter(completed=None, removed_at=None), child)
        progress = Progress(child)
        child.charts = progress.charts()
        child.round_count = len(progress.recent)
        return render(request, "child.html", {"child": child, "appearance": child.appearance, "world": THEMES[child.lesson_theme], "queue": queue,
                      "suggestions": [] if queue else progress.recommendations()})
    return render(request, "welcome.html")


def decorate(rows, child=None):
    rows = list(rows)
    for row in rows:
        row.info = assignment_lesson(row, child.lesson_theme if child else None) if isinstance(row, Assignment) else LESSONS[row.lesson]
    return rows


@login_required
@require_POST
def add_child(request):
    name = request.POST.get("nickname", "").strip()
    if not 0 < len(name) <= 40:
        return HttpResponseBadRequest("Enter a nickname up to 40 characters.")
    Learner.objects.create(parent=request.user, nickname=name)
    return redirect("home")


def requested_round(key, value):
    try:
        number = int(value)
    except (ValueError, TypeError):
        raise Http404
    if not 0 <= number < round_count(key):
        raise Http404
    return number


@login_required
@require_http_methods(["GET", "POST"])
def library(request, pk):
    child = get_object_or_404(Learner, parent=request.user, pk=pk)
    release_due(child)
    category = request.GET.get("category", "")
    help_mode = request.GET.get("participation", "")
    tier = request.GET.get("tier", "")
    fit_label = request.GET.get("fit", "")
    progress = Progress(child)
    matching = {key: lesson for key, lesson in CURRENT_LESSONS.items()
                if (not category or lesson["category"] == category)
                and (not help_mode or lesson["participation"] == help_mode)
                and (not tier or tier == ("checkin" if lesson.get("checkin") else str(lesson["level"])))
                and (not fit_label or progress.label(lesson) == fit_label)}
    if request.method == "POST":
        if request.POST.get("action") == "all":
            added, active = queue_available(child, matching)
            note = f"Added {len(added)} lesson{'s' if len(added) != 1 else ''} to {child.nickname}’s queue."
        else:
            key = request.POST.get("lesson")
            if key not in LESSONS:
                return HttpResponseBadRequest("Choose a lesson from the library.")
            variation = requested_round(key, request.POST["variation"]) if "variation" in request.POST else None
            try:
                letters = letter_selection(request.POST["letters"]) if key == PATCH and "letters" in request.POST else None
            except ValueError as error:
                return HttpResponseBadRequest(str(error))
            purpose = request.POST.get("purpose", Purpose.PRACTICE)
            if purpose not in Purpose.values:
                return HttpResponseBadRequest("Choose a session purpose.")
            policy = read_token(child,key,request.POST["focus"]) if request.POST.get("focus") else None
            added, active = queue_available(child, [key], variation, letters, purpose=purpose, policy=policy)
            title = summary(key, LESSONS[key], child.lesson_theme)["title"]
            note = (f"{title} added to {child.nickname}’s queue." if added else
                    f"{title} is already in {child.nickname}’s queue.")
        if request.headers.get("Accept") == "application/json":
            return JsonResponse({"active": sorted(active), "message": note})
        messages.success(request, note)
        return redirect(request.get_full_path())

    active = active_lesson_keys(child)
    histories = defaultdict(list)
    for key, number in child.assignment_set.order_by("pk").values_list("lesson", "variation"):
        key = CURRENT_VERSION.get(key, key)
        histories[key].append(number)
    today = timezone.localdate()
    groups = {}
    queued_matches = {}
    for key, lesson in matching.items():
        if key not in active:
            info = dict(summary(key, lesson, child.lesson_theme))
            completions = progress.attempted.get(key)
            if completions:
                info["last_completed"] = completions[0]
                days = (today - timezone.localdate(completions[0])).days
                info["last_completed_label"] = {0: "today", 1: "yesterday"}.get(days, f"{days} days ago")
            groups.setdefault(lesson["category"], []).append((key, info, suggested_round(child, key, histories[key]), progress.label(lesson)))
        elif request.GET.get("browse") == "schedule":
            queued_matches[key] = summary(key, lesson, child.lesson_theme)["title"]
    return render(request, "library.html", {
        "catalog_query": urlencode({"catalog": "1", **selected_fields(request, CATALOG_FILTERS)}),
        "schedule_query": urlencode(selected_fields(request, SCHEDULING_FIELDS)), "queued_matches": queued_matches,
        "batch_keys": ",".join(key for key in matching if key not in active),
        "tier": tier, "tiers": ["1", "2", "3", "4", "5"], "fit_label": fit_label, "fits": FIT_LABELS,
        "child": child, "groups": groups, "category": category, "help_mode": help_mode,
        "world": THEMES[child.lesson_theme], "available": len(matching.keys() - active), "matches": bool(matching),
        "categories": sorted({lesson["category"] for lesson in CURRENT_LESSONS.values()}),
        "modes": ["Independent", "Parent required"],
    })


@login_required
def assignment_history(request, pk):
    child = get_object_or_404(Learner, parent=request.user, pk=pk)
    rows = child.assignment_set.annotate(
        history_date=Coalesce("removed_at", "completed", "assigned_at"),
        status=Case(
            When(removed_at__isnull=False, then=Value("Removed")),
            When(completed__isnull=False, skipped__gt=0, then=Value("Finished with skips")),
            When(completed__isnull=False, then=Value("Completed")),
            When(Q(step__gt=0) | Q(retries__gt=0) | Q(round_snapshot__has_key="_opened_theme"),
                 then=Value("In progress")),
            default=Value("Queued"),
        ),
    )
    versions = {}
    for key in rows.order_by().values_list("lesson", flat=True).distinct():
        versions.setdefault(CURRENT_VERSION.get(key, key), []).append(key)
    lesson_options = sorted(((key, summary(key, LESSONS[key], child.lesson_theme)["title"]) for key in versions),
                            key=lambda option: option[1])
    months = rows.datetimes("history_date", "month", order="DESC")
    month_options = {date.strftime("%Y-%m"): date for date in months}
    month = request.GET.get("month", "")
    lesson = request.GET.get("lesson", "")
    status = request.GET.get("status", "")
    if month:
        date = month_options.get(month)
        rows = rows.filter(history_date__year=date.year, history_date__month=date.month) if date else rows.none()
    if lesson:
        rows = rows.filter(lesson__in=versions.get(lesson, []))
    if status:
        rows = rows.filter(status=status)
    page = Paginator(rows.order_by(F("history_date").desc(nulls_last=True), "-pk"), 20).get_page(request.GET.get("page"))
    page.object_list = decorate(page.object_list.prefetch_related("question_attempts", "samples"), child)
    for row in page.object_list:
        populate_history(row)
    return render(request, "assignment_history.html", {
        "child": child, "page": page, "lesson_options": lesson_options, "month_options": month_options,
        "statuses": ("Completed", "Finished with skips", "In progress", "Queued", "Removed"),
        "month": month, "lesson": lesson, "status": status,
    })


@login_required
@require_http_methods(["GET", "POST"])
def preview(request, pk, key, step):
    child = get_object_or_404(Learner, parent=request.user, pk=pk)
    lesson = LESSONS.get(key)
    if not lesson:
        raise Http404
    number = requested_round(key, request.GET.get("v", 0))
    if request.GET.get("shuffle") == "1":
        selected = random.SystemRandom().randrange(round_count(key)-1)
        query = request.GET.copy()
        query.pop("shuffle")
        query["v"] = str(selected + (selected >= number))
        return redirect(reverse("preview", args=[pk, key, 0]) + "?" + query.urlencode())
    try:
        letters = letter_selection(request.GET["letters"]) if key == PATCH and "letters" in request.GET else None
    except ValueError as error:
        return HttpResponseBadRequest(str(error))
    purpose = request.GET.get("purpose", Purpose.PRACTICE)
    if purpose not in Purpose.values:
        raise Http404
    mode = request.GET.get("mode")
    if mode not in (None, "only", "mixed"):
        raise Http404
    if request.GET.get("focus"):
        policy = read_token(child, key, request.GET["focus"])
    else:
        policy = policy_for(child, key, purpose, mode=mode)
    raw = compile_round(key, number, letters, policy)
    if step > len(raw["items"]):
        raise Http404
    preview_theme = policy.get("theme", child.lesson_theme)
    lesson = themed_round(key, raw, preview_theme, number)
    round_query = f"&letters={letters}" if letters else ""
    focus_token = token(child,key,policy) if policy else ""
    if focus_token:
        round_query += "&focus=" + focus_token
    return_fields = selected_fields(request, SCHEDULING_FIELDS)
    schedule_query = urlencode(return_fields)
    if schedule_query:
        round_query += "&" + schedule_query
    if purpose != Purpose.PRACTICE:
        round_query += f"&purpose={purpose}"
    action_token = focus_token or token(child,key,{})
    schedule_round_query = round_query if focus_token else round_query + "&focus=" + action_token
    library_url = reverse("library", args=[pk])
    catalog = request.GET.get("catalog", "")
    catalog_fields = {}
    anchor = ""
    if catalog == "1" or re.fullmatch(r"[0-9]{1,5}:-?[0-9]{1,7}:[01]", catalog):
        filters = selected_fields(request, CATALOG_FILTERS)
        catalog_fields = {"catalog": catalog, **filters}
        round_query += "&" + urlencode(catalog_fields)
        return_fields.update(filters)
        if catalog != "1":
            return_fields["catalog"] = catalog
        anchor = f"#lesson-{key}"
    library_url += ("?" + urlencode(return_fields) if return_fields else "") + anchor

    def preview_url(target):
        url = reverse("preview", args=[pk, key, target])
        return f"{url}?v={number}{round_query}" if number or round_query else url

    finished = step == len(lesson["items"])
    context = {
        "preview": True, "appearance": child.appearance, "child": child, "key": key, "step": step, "lesson": lesson,
        "action_token": action_token, "focus_token": focus_token, "round_query": round_query, "purpose": purpose, "schedule_query": schedule_query,
        "library_url": library_url, "catalog_fields": catalog_fields, "schedule_round_query": schedule_round_query,
        "session_purpose": Purpose(purpose).label if purpose != Purpose.PRACTICE else "", "feedback_kinds": LessonFeedback.Kind.choices, "finished": finished, "variation": number,
        "next_variant": (number+1) % round_count(key),
        "already_queued": CURRENT_VERSION.get(key, key) in active_lesson_keys(child),
    }
    if request.method == "POST" and request.POST.get("action") == "feedback":
        kind = request.POST.get("kind")
        note = request.POST.get("note", "").strip()
        if kind not in LessonFeedback.Kind.values or len(note) > 1500:
            return HttpResponseBadRequest("Choose a feedback type and use at most 1500 characters.")
        LessonFeedback.objects.create(parent=request.user, lesson=key, step=None if finished else step,
                                      kind=kind, note=note, variation=number,
                                      preview_settings={"theme": preview_theme, "letters": letters, "purpose": purpose, **({"round":raw} if policy else {})})
        if request.headers.get("Accept") == "application/json":
            return JsonResponse({"saved": True})
        messages.success(request, "Feedback saved. Thank you for helping shape this lesson.")
        return redirect(preview_url(step))
    return render_preview(request, context, preview_url)


@login_required
@require_http_methods(["GET", "POST"])
def feedback_round(request, pk):
    notes = LessonFeedback.objects.all()
    reviewer = request.user.is_staff or request.user.has_perm("pilot.review_lessons")
    if not reviewer:
        notes = notes.filter(parent=request.user)
    note = get_object_or_404(notes, pk=pk)
    key, number = note.lesson, note.variation
    if key not in LESSONS:
        raise Http404
    saved = note.preview_settings
    letters = saved.get("letters")
    raw = discovery_round(key, number, letters) if letters and key == PATCH else build_round(key, number)
    lesson = themed_round(key, saved.get("round",raw), saved.get("theme", "garden"), number)
    try:
        step = int(request.GET.get("step", note.step or 0))
    except ValueError:
        raise Http404
    if not 0 <= step <= len(lesson["items"]):
        raise Http404

    # Carry the reviewer's filters through the round trip without accepting a return URL.
    dashboard = reviewer and ("dashboard" in request.GET or
                              (note.parent_id != request.user.pk and not request.user.is_staff))
    params = {k: v for k, v in request.GET.items() if k in ("lesson", "flag", "state", "resolution", "page")} if dashboard else {}
    back = reverse("dashboard" if dashboard else "feedback_history")
    if params:
        back += "?" + urlencode(params)
    if dashboard:
        reopen_url = back
    elif note.parent_id == request.user.pk:
        reopen_url = reverse("reopen_feedback", args=[note.pk])
    else:
        reopen_url = reverse("dashboard")
    if dashboard:
        params["dashboard"] = "1"

    def preview_url(target):
        return reverse("feedback_round", args=[pk]) + "?" + urlencode({**params, "step": target})

    context = {
        "preview": True, "feedback_entry": note, "key": key, "lesson": lesson, "step": step, "variation": number,
        "finished": step == len(lesson["items"]), "purpose": saved.get("purpose", Purpose.PRACTICE),
        "feedback_back": f"{back}#note-{pk}", "reopen_url": reopen_url,
        "session_purpose": Purpose(saved["purpose"]).label if saved.get("purpose", Purpose.PRACTICE) != Purpose.PRACTICE else "",
    }
    return render_preview(request, context, preview_url)


def render_preview(request, context, preview_url):
    key, lesson, step = context["key"], context["lesson"], context["step"]
    context["preview_steps"] = [preview_url(i) for i in range(len(lesson["items"]))]
    if context["finished"]:
        return render(request, "preview_done.html", context)
    item = lesson["items"][step]
    if "shape" in item:
        item = art_item(item)
    context["item"] = item
    context.update(lesson_clips(item, key))
    if request.method == "POST":
        if "board" in item and request.POST.get("action") in {"run", "hint", "parent"}:
            return puzzle_action(request, item)
        if request.POST.get("action") == "skip":
            return redirect(preview_url(step+1))
        accepted, artwork = lesson_response(request, lesson, item)
        checkin = (context["purpose"] != Purpose.PRACTICE or lesson.get("checkin")) and evidence_method(lesson) == "answer"
        if accepted or checkin and submitted_response(request.POST, lesson, item):
            if artwork:
                messages.success(request, artwork["feedback"])
            return answer_transition(request, preview_url(step+1), lesson, accepted, final_step=step+1 == len(lesson["items"]))
        if request.headers.get("Accept") == "application/json":
            return JsonResponse({"result": "retry"})
        context["error"] = "Take another look. You can try again."
    return render(request, "play.html", context)


@login_required
def feedback_history(request):
    rows = LessonFeedback.objects.prefetch_related("replies")
    if not request.user.is_staff:
        rows = rows.filter(parent=request.user)
    enabled = FeedbackEmailPreference.objects.filter(parent=request.user, enabled=True).exists()
    return render(request, "feedback_history.html", {"rows": decorate(rows), "notify": enabled})


@login_required
@require_POST
def feedback_preferences(request):
    enabled = request.POST.get("notify") == "on"
    if enabled and not request.user.email:
        messages.error(request, "Add an email address to your account before enabling notifications.")
    else:
        FeedbackEmailPreference.objects.update_or_create(parent=request.user, defaults={"enabled": enabled})
        messages.success(request, "Email preference saved.")
    return redirect("feedback_history")


@login_required
@require_POST
def manage(request, pk):
    child = get_object_or_404(Learner, pk=pk, parent=request.user)
    release_due(child)
    action = request.POST.get("action")
    if action == "play":
        request.session.flush()
        request.session["child"] = child.pk
    elif action in {"appearance", "reset-appearance"}:
        accent, font = "", "default"
        if action == "appearance":
            accent = request.POST.get("accent", "") if request.POST.get("use_accent") else ""
            font = request.POST.get("font", "default")
            if (accent and not re.fullmatch(r"#[0-9a-fA-F]{6}", accent)) or font not in dict(FONT_CHOICES):
                return HttpResponseBadRequest("Choose a valid color and font.")
        child.accent, child.font = accent.lower(), font
        child.save(update_fields=["accent", "font"])
        messages.success(request, f"Saved {child.nickname}’s lesson appearance.")
    elif action == "lesson-audio":
        child.autoplay_directions = request.POST.get("autoplay_directions") == "on"
        child.save(update_fields=["autoplay_directions"])
        messages.success(request, f"Saved {child.nickname}’s lesson audio setting.")
    elif action == "theme":
        theme = request.POST.get("theme")
        if theme not in THEMES:
            return HttpResponseBadRequest("Choose a lesson theme.")
        child.lesson_theme = theme
        child.save(update_fields=["lesson_theme"])
        messages.success(request, f"{child.nickname}’s lesson theme is {THEMES[theme]['label']}.")
    elif action == "assign" and request.POST.get("lesson") in LESSONS:
        queue_available(child, [request.POST["lesson"]])
    elif action == "remove":
        try:
            row_id = int(request.POST.get("row", ""))
        except ValueError:
            return HttpResponseBadRequest("Choose an assignment from the queue.")
        child.assignment_set.filter(pk=row_id, completed=None, removed_at=None).update(removed_at=timezone.now())
    elif action == "remove-all":
        child.assignment_set.filter(completed=None, removed_at=None).update(removed_at=timezone.now())
    elif action == "first":
        row = get_object_or_404(child.assignment_set, pk=request.POST["row"], completed=None, removed_at=None)
        first = child.assignment_set.filter(completed=None, removed_at=None).first()
        row.position = first.position-1
        row.save(update_fields=["position"])
    else:
        return HttpResponseBadRequest("Unknown action.")
    return redirect("home")


@require_POST
@transaction.atomic
def start_suggestion(request):
    if request.user.is_authenticated:
        raise Http404
    pk = request.session.get("child")
    # Acquire the shared learner write lock before checking the empty queue (also on SQLite).
    if not Learner.objects.filter(pk=pk).update(nickname=F("nickname")):
        raise Http404
    child = Learner.objects.get(pk=pk)
    release_due(child)
    if child.assignment_set.filter(completed=None, removed_at=None).exists():
        return redirect("home")
    key = request.POST.get("lesson")
    if key not in {entry["key"] for entry in Progress(child).recommendations()}:
        return redirect("home")
    return redirect("play", assign_lesson(child, key, policy=policy_for(child,key,mode="mixed")).pk)


def key_pace(request, catalog, item):
    if catalog["strand"] != "Keyboard use" or catalog["kind"] not in {"key", "type"}:
        return None
    try:
        elapsed = int(request.POST.get("active_ms", ""))
    except ValueError:
        return None
    if not 1 <= elapsed <= 3_600_000:
        return None
    return max(1, round(elapsed / len(item["answer"])))


def play(request, pk):
    if request.user.is_authenticated:
        return redirect("home")
    row = get_object_or_404(Assignment.objects.select_related("learner"), pk=pk, learner_id=request.session.get("child"))
    if row.completed or row.removed_at:
        return redirect("home")
    raw = row.round_snapshot or ORIGINALS[row.lesson]
    if "_opened_theme" not in raw:
        # Pin the first rendered theme so a parent changing it cannot change an answer mid-round.
        theme = "garden" if row.step or row.retries or request.method == "POST" else row.learner.lesson_theme
        if not raw.get("_set_round") and not row.step and not row.retries and request.method == "GET":
            raw = (discovery_round(row.lesson, row.variation, raw["letters"])
                   if row.lesson == PATCH and raw.get("letters") else build_round(row.lesson, row.variation))
        snapshot = dict(raw, _opened_theme=theme)
        if Assignment.objects.filter(pk=row.pk, round_snapshot=row.round_snapshot).update(round_snapshot=snapshot):
            row.round_snapshot = snapshot
        else:
            row.refresh_from_db()
            if row.completed or row.removed_at:
                return redirect("home")
    lesson = assignment_lesson(row)
    item = lesson["items"][row.step]
    if "shape" in item:
        item = art_item(item)
    error = ""
    if request.method == "POST":
        current = Assignment.objects.filter(pk=pk, step=row.step, completed=None, removed_at=None)
        if request.POST.get("step") != str(row.step):
            return redirect("play", pk)
        if "board" in item and request.POST.get("action") in {"run", "hint", "parent"}:
            return puzzle_action(request, item, row)
        try:
            submission = uuid.UUID(request.POST["submission"]) if request.POST.get("submission") else None
        except ValueError:
            return HttpResponseBadRequest("Reopen this question and try again.")
        if submission:
            current = current.exclude(question_attempts__submission=submission)
        skip = request.POST.get("action") == "skip"
        accepted, artwork = (False, None) if skip else lesson_response(request, lesson, item)
        catalog = LESSONS[row.lesson]
        assessing = row.purpose != Purpose.PRACTICE or catalog.get("checkin", False)
        method = evidence_method(catalog)
        checkin = assessing and method == "answer"
        if checkin and not skip and not submitted_response(request.POST, lesson, item):
            return redirect("play", pk)
        advance = skip or accepted or checkin
        done = advance and row.step+1 == len(lesson["items"])
        tier_gain = None
        with transaction.atomic():
            if connection.features.has_select_for_update:
                Learner.objects.select_for_update().get(pk=row.learner_id)
            changes = {"retries": F("retries") + int(not accepted and not skip)}
            if skip:
                changes["skipped"] = F("skipped") + 1
            if advance:
                changes.update(step=F("step")+1, completed=timezone.now() if done else None)
                if artwork:
                    changes["artwork"] = artwork
            updated = current.update(**changes)
            help_used = int((lesson["kind"] == "basket" or lesson.get("tool") == "coins") and request.POST.get("amount_hint") == "1")
            if updated and advance and "board" in item:
                # The guarded update holds the row through reading and clearing this step's help.
                saved = Assignment.objects.filter(pk=pk)
                help_used = saved.values_list("puzzle_help", flat=True).get()
                if help_used:
                    saved.update(puzzle_help=0)
            score = item_score(lesson["kind"], artwork)
            if method == "observation":
                score = None
            if "board" in item:
                score = 100 if accepted else None
            pace = key_pace(request, catalog, item) if not skip else None
            if updated:
                record_attempt(row, item, lesson, request.POST, submission=submission, method=method, accepted=accepted, skip=skip,
                               advanced=advance, score=score, pace=pace, help_used=help_used)
            if updated and not skip and score is not None:
                sample, created = SkillSample.objects.get_or_create(
                    assignment=row, step=row.step, defaults={
                        "direct": direct_target(row.lesson, item, row.step), "strand": catalog["strand"], "level": item.get("level",catalog["level"]),
                        "score": score if accepted else 0, "puzzle_help": help_used,
                        "ms_per_key": pace if accepted else None,
                    })
                if created and not help_used:
                    milestone = record_tier(sample, row.learner_id)
                    if accepted:
                        tier_gain = milestone
        if updated:
            if skip:
                action = "Skipped"
            elif lesson.get("tool") == "sort":
                action = "Sorted the baskets" if accepted else "Tried sorting the baskets"
            elif lesson["kind"] in {"key", "choice", "type"}:
                action = "Answered " + request.POST.get("answer", "")[:80]
            else:
                action = "Finished" if advance else "Tried again"
            celebration = success_result(lesson, done) if accepted and request.headers.get("Accept") == "application/json" else None
            if celebration == "advance":
                celebration = None
            transaction.on_commit(lambda: recent_response(row, lesson["title"], action, celebration, request.POST, tier_gain), robust=True)
        if done and updated:
            messages.success(request, artwork["feedback"] if artwork else f"Finished {lesson['title']}! Well done.")
        if advance or not updated:
            destination = reverse("home") if done else reverse("play", args=[pk])
            return answer_transition(request, destination, lesson, bool(updated and accepted), tier_gain, final_step=done)
        if request.headers.get("Accept") == "application/json":
            reply = {"result": "retry"}
            if submission:
                reply["submission"] = uuid.uuid4()
            return JsonResponse(reply)
        error = "Take another look. You can try again."
    return render(request, "play.html", {"session_purpose": row.get_purpose_display() if row.purpose != Purpose.PRACTICE else "", **lesson_clips(item, row.lesson), "key": row.lesson, "autoplay_directions": row.learner.autoplay_directions and not error, "appearance": row.learner.appearance, "assignment_id": row.pk, "submission": uuid.uuid4(), "puzzle_help": row.puzzle_help, "time_keys": LESSONS[row.lesson]["strand"] == "Keyboard use", "step": row.step,"lesson": lesson,"item": item,"error": error})
