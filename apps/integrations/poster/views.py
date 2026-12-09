"""Poster's return after the owner's login (PQ-058, step 2) and Poster's
webhooks (step 4, ``webhook``).

Poster sends the browser back here with ``code`` and ``account``. After a
press of «Подключить Poster» in this browser's Admin session it connects that
venue (``services.take_started_connection``); a failure goes back to the
Poster page of Admin with the reason. A spot that starts working at once
brings the menu at once (``bring_menu``, step 3).

Without a press it is an installation from Poster's catalog (step 8.3б):
``install`` shows whose Poster it is and lets the owner of a venue in Botera
log in and connect it (``services.link_installation``).
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.integrations.poster import services, webhooks
from apps.integrations.poster.menu_sync import PosterSyncError, sync_menu
from core.i18n import _


def bring_menu(request: HttpRequest, connection) -> None:
    """The menu from Poster now, with what happened in messages; the
    connection stays whatever Poster answers."""

    try:
        report = sync_menu(connection_id=connection.pk, user=request.user)
    except PosterSyncError as exc:
        messages.warning(request, _(
            "Меню из Poster не загрузилось: {reason}. Нажмите «Обновить меню» позже.",
            reason=str(exc).rstrip("."),
        ))
        return
    messages.success(request, report.summary())
    for note in report.notes():
        messages.warning(request, note)


@require_GET
def oauth_callback(request: HttpRequest) -> HttpResponse:
    if services.SESSION_KEY not in request.session:
        return _installed(request)  # from Poster's catalog (8.3б)
    if not (request.user.is_authenticated and request.user.is_staff):
        return redirect_to_login(request.get_full_path(), login_url=reverse("admin:login"))
    poster_page = reverse("admin:poster_posterconnection_changelist")
    if request.GET.get("error"):
        request.session.pop(services.SESSION_KEY, None)
        messages.warning(request, _("Вход в Poster отменён — Poster не подключён."))
        return HttpResponseRedirect(poster_page)
    try:
        partner_id = services.take_started_connection(session=request.session, user=request.user)
        connection = services.finish_connection(
            user=request.user,
            partner_id=partner_id,
            account=request.GET.get("account", ""),
            code=request.GET.get("code", ""),
        )
    except services.PosterConnectError as exc:
        messages.warning(request, str(exc))
        return HttpResponseRedirect(poster_page)
    if connection.status == connection.Status.ACTIVE:
        messages.success(request, _("Poster подключён."))
        bring_menu(request, connection)
    else:
        messages.success(request, _("Poster подключён. Выберите, какая точка — это заведение."))
    return HttpResponseRedirect(
        reverse("admin:poster_posterconnection_change", args=[connection.pk]),
    )


def _install_page(request: HttpRequest, context: dict, status: int = 200) -> HttpResponse:
    from django.contrib import admin

    context = {**admin.site.each_context(request), "title": _("Установка из Poster"), **context}
    return render(request, "poster/install.html", context, status=status)


def _installed(request: HttpRequest) -> HttpResponse:
    if request.GET.get("error"):
        return _install_page(request, {"error": _(
            "Установка в Poster отменена — Botera Shop не подключён."
        )})
    try:
        services.receive_installation(
            session=request.session, account=request.GET.get("account", ""),
            code=request.GET.get("code", ""),
        )
    except services.PosterConnectError as exc:
        return _install_page(request, {"error": str(exc)}, status=400)
    return HttpResponseRedirect(reverse("poster:install"))


@require_http_methods(["GET", "POST"])
def install(request: HttpRequest) -> HttpResponse:
    """Botera Shop installed in Poster (8.3б): whose Poster it is; the owner
    of a venue in Botera logs in and connects it. Only the installation of
    this browser's session — never one named in the request."""

    installation = services.session_installation(request.session)
    if installation is None:
        return _install_page(request, {"error": _(
            "Установка не найдена или устарела. Установите Botera Shop в Poster ещё раз."
        )}, status=410)
    staff = request.user.is_authenticated and request.user.is_staff
    if request.method == "POST" and request.POST.get("action") == "request":
        try:
            installation = services.request_installation(
                installation_id=installation.pk, name=request.POST.get("name", ""),
                phone=request.POST.get("phone", ""), venue_name=request.POST.get("venue", ""),
                comment=request.POST.get("comment", ""),
            )
        except services.PosterConnectError as exc:
            context = _install_context(request, installation, str(exc))
            context["form"] = request.POST
            return _install_page(request, context, status=400)
        return _install_page(request, _install_context(request, installation))
    if request.method == "POST":
        if not staff:
            return redirect_to_login(reverse("poster:install"),
                                     login_url=reverse("admin:login"))
        try:
            connection = services.link_installation(
                installation_id=installation.pk, user=request.user,
                partner_id=request.POST.get("partner") or None,
            )
        except services.PosterConnectError as exc:
            return _install_page(request, _install_context(request, installation, str(exc)),
                                 status=400)
        request.session.pop(services.INSTALL_SESSION_KEY, None)
        if connection.status == connection.Status.ACTIVE:
            messages.success(request, _("Poster подключён."))
            bring_menu(request, connection)
        else:
            messages.success(request,
                             _("Poster подключён. Выберите, какая точка — это заведение."))
        return HttpResponseRedirect(
            reverse("admin:poster_posterconnection_change", args=[connection.pk]),
        )
    return _install_page(request, _install_context(request, installation))


def _install_context(request: HttpRequest, installation, error: str = "") -> dict:
    from apps.integrations.poster.models import PosterConnection

    staff = request.user.is_authenticated and request.user.is_staff
    venues = services.owned_venues(request.user) if staff else []
    # A venue already on another Poster is switched to this one: the page says so.
    current = {
        connection.partner_id: connection.account
        for connection in PosterConnection.objects.filter(partner__in=venues)
        .exclude(status=PosterConnection.Status.DISCONNECTED)
    }
    return {
        "installation": installation,
        "spots": ", ".join(spot.get("name", "") for spot in installation.available_spots),
        "logged_in": staff,
        "login_url": reverse("admin:login") + "?next=" + reverse("poster:install"),
        "venues": [
            {"id": venue.pk, "name": venue.name, "poster": current.get(venue.pk, "")}
            for venue in venues
        ],
        "error": error,
        "requested": installation.status == installation.Status.REQUESTED,
        "form": {"venue": installation.venue_name, "name": installation.contact_name,
                 "phone": installation.contact_phone, "comment": installation.comment},
    }


@csrf_exempt
@require_POST
def webhook(request: HttpRequest) -> HttpResponse:
    """Poster's event: kept if signed, done by a task (``webhooks``)."""

    body = webhooks.read_body(request.body)
    if body is None or not webhooks.signature_ok(body, settings.POSTER_APPLICATION_SECRET):
        return JsonResponse({"status": "error"}, status=403)
    webhooks.receive(body)
    return JsonResponse({"status": "accept"})
