from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic import RedirectView

from . import account, views

urlpatterns = [
    path("", views.home, name="home"),
    path("jobs/", views.jobs_page, name="jobs_page"),  # backups, and the prune and gc jobs
    path("restore/", views.restore_page, name="restore_page"),
    path("manage/", views.manage_page, name="manage_page"),  # the backups of a target: protect, delete
    path("snapshots/", views.snapshots_page, name="snapshots_page"),  # those kept on the nodes
    path("backups/", RedirectView.as_view(pattern_name="manage_page", permanent=True)),  # its former address
    path("backup/", RedirectView.as_view(pattern_name="jobs_page", permanent=True)),  # the Jobs page's former address
    path("account/", account.account, name="account"),  # the signed-in user's details and password
    path("login/", auth_views.LoginView.as_view(template_name="antigrafa/login.html"), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("api/status", views.status, name="status"),
    path("api/overview", views.overview, name="overview"),
    path("api/running", views.running, name="running"),
    path("api/guests", views.guests, name="guests"),
    path("api/backups", views.backups, name="start"),  # GET: list, POST: start a backup
    path("api/backups/<int:run_id>/cancel", views.cancel, name="cancel"),  # any run: backup or restore
    path("api/restores", views.restore, name="restore"),
    path("api/restore-locations", views.restore_locations, name="restore_locations"),
    path("api/catalog", views.catalog, name="catalog"),  # every backup of a target, for the Manage page
    path("api/catalog/protect", views.protect, name="protect"),
    path("api/catalog/delete", views.delete, name="delete"),
    path("api/catalog/gc", views.gc, name="gc"),  # the garbage collection of a target now
    path("api/catalog/retention", views.retention, name="retention"),  # GET: what the retention would delete
    path("api/catalog/prune", views.prune, name="prune"),  # POST: apply it, the backups of the preview only
    path("api/snapshots", views.snapshots, name="snapshots"),  # on the nodes of a source
    path("api/snapshots/delete", views.delete_snapshots, name="delete_snapshots"),
    path("api/queue", views.queue, name="queue"),  # the runs waiting for their turn, in their order
    path("api/queue/<str:entry_id>/move", views.queue_move, name="queue_move"),
    path("api/queue/<str:entry_id>/cancel", views.queue_cancel, name="queue_cancel"),
    path("api/jobs", views.jobs, name="jobs"),
    path("api/jobs/<str:name>/run", views.run_job, name="run_job"),
]
