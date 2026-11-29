"""First-boot database bootstrap.

Designed to be safe to run on every start:

* resolves the configured engine (``sqlite`` / ``postgresql``);
* waits for PostgreSQL to accept connections;
* creates the target database when it does not exist yet;
* applies migrations;
* seeds default models and the first administrator once.

The installer calls this before starting web/analysis processes, so a fresh
appliance needs zero manual SQL.
"""
import os
import secrets
import stat
import time
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connections


def _say(style, message):
    style.write("[db] %s" % message)


class Command(BaseCommand):
    help = "首次部署：检测/创建数据库，执行迁移并写入初始数据（幂等）"

    def add_arguments(self, parser):
        parser.add_argument("--wait", type=int, default=30,
                            help="等待数据库就绪的秒数，默认 30")
        parser.add_argument("--no-migrate", action="store_true",
                            help="只检查/创建数据库，不执行迁移")
        parser.add_argument("--no-seed", action="store_true",
                            help="不写入默认模型和管理员账号")
        parser.add_argument("--reset", action="store_true",
                            help="删除并重建数据库（会丢弃全部数据）")
        parser.add_argument("--yes", action="store_true",
                            help="配合 --reset，跳过交互确认")

    def handle(self, *args, **options):
        config = settings.DATABASES["default"]
        engine = str(config.get("ENGINE") or "")

        if engine.endswith("postgresql"):
            self._bootstrap_postgres(config, options)
        elif engine.endswith("sqlite3"):
            self._bootstrap_sqlite(config, options)
        else:
            raise CommandError("不支持的数据库引擎: %s" % engine)

        connections.close_all()

        if not options["no_migrate"]:
            _say(self.stdout, "应用数据库迁移...")
            call_command("migrate", interactive=False, fake_initial=True,
                         verbosity=1 if options["verbosity"] > 1 else 0)

        if not options["no_seed"]:
            self._seed()

        self._report()

    # ------------------------------------------------------------------ sqlite
    def _bootstrap_sqlite(self, config, options):
        path = Path(str(config.get("NAME")))
        _say(self.stdout, "engine=sqlite3 path=%s" % path)
        if options["reset"]:
            self._confirm_reset(path.name, options)
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(path) + suffix)
                if candidate.exists():
                    candidate.unlink()
            _say(self.stdout, "已删除旧数据库文件")
        if path.exists():
            _say(self.stdout, "数据库已存在，继续检查迁移")
        else:
            _say(self.stdout, "首次部署：迁移时将自动创建数据库文件")

    # -------------------------------------------------------------- postgresql
    def _bootstrap_postgres(self, config, options):
        try:
            import psycopg
        except ImportError as error:
            raise CommandError(
                "缺少 PostgreSQL 驱动，请先执行: pip install 'psycopg[binary]'") from error

        name = str(config.get("NAME") or "")
        params = {
            "host": config.get("HOST") or "127.0.0.1",
            "port": int(config.get("PORT") or 5432),
            "user": config.get("USER") or "",
            "password": config.get("PASSWORD") or "",
            "connect_timeout": int((config.get("OPTIONS") or {}).get("connect_timeout") or 5),
        }
        _say(self.stdout, "engine=postgresql %s:%s/%s user=%s"
             % (params["host"], params["port"], name, params["user"]))

        if options["reset"]:
            self._confirm_reset(name, options)
            self._postgres_drop(psycopg, params, name)

        if self._postgres_wait(psycopg, params, name, options["wait"]):
            _say(self.stdout, "数据库已存在")
            self._postgres_guard_existing(psycopg, params, name)
            return

        _say(self.stdout, "未检测到目标库，尝试自动创建")
        self._postgres_create(psycopg, params, name)
        _say(self.stdout, "数据库 %s 创建完成" % name)

    def _postgres_wait(self, psycopg, params, name, wait):
        """Return True when the *target* database already accepts connections."""
        deadline = time.time() + max(0, wait)
        last_error = None
        while True:
            try:
                with psycopg.connect(dbname=name, **params) as connection:
                    connection.execute("SELECT 1")
                return True
            except psycopg.OperationalError as error:
                last_error = error
                # psycopg cannot expose a SQLSTATE for connection-time errors
                # (the server rejects the startup packet), so the "database
                # does not exist" case has to be recognised from the message.
                message = str(error).lower()
                missing_database = (
                    getattr(error, "sqlstate", "") == "3D000"  # invalid_catalog_name
                    or ("database" in message and "does not exist" in message)
                    or ("数据库" in message and "不存在" in message)
                )
                if missing_database:
                    return False
                if time.time() >= deadline:
                    raise CommandError(
                        "无法连接 PostgreSQL（%s:%s）：%s"
                        % (params["host"], params["port"], str(error).strip()))
                time.sleep(1)

    def _postgres_maintenance(self, psycopg, params):
        for maintenance_db in ("postgres", "template1"):
            try:
                connection = psycopg.connect(dbname=maintenance_db, autocommit=True, **params)
                return connection
            except psycopg.OperationalError:
                continue
        raise CommandError("无法连接维护库 postgres/template1，请检查账号权限")

    def _postgres_create(self, psycopg, params, name):
        with self._postgres_maintenance(psycopg, params) as connection:
            try:
                connection.execute(
                    'CREATE DATABASE "%s" ENCODING \'UTF8\' TEMPLATE template0' % name.replace('"', '""'))
            except psycopg.errors.DuplicateDatabase:
                return
            except psycopg.errors.InsufficientPrivilege as error:
                raise CommandError(
                    "账号 %s 没有建库权限。请让 DBA 执行：\n"
                    "  CREATE DATABASE \"%s\" OWNER %s ENCODING 'UTF8' TEMPLATE template0;\n"
                    "或授予 CREATEDB：ALTER ROLE %s CREATEDB;"
                    % (params["user"], name, params["user"], params["user"])) from error

    def _postgres_guard_existing(self, psycopg, params, name):
        """Never create tables inside somebody else's schema."""
        with psycopg.connect(dbname=name, **params) as connection:
            rows = connection.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'").fetchall()
        tables = {row[0] for row in rows}
        if tables and "django_migrations" not in tables:
            raise CommandError(
                "数据库 %s 已存在且非空，但没有 django_migrations；"
                "为避免写入其他系统的数据，已中止。确认可清空请加 --reset --yes" % name)

    def _postgres_drop(self, psycopg, params, name):
        with self._postgres_maintenance(psycopg, params) as connection:
            try:
                connection.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)'
                                   % name.replace('"', '""'))
            except psycopg.errors.InsufficientPrivilege as error:
                raise CommandError("当前账号没有删库权限，无法执行 --reset") from error
        _say(self.stdout, "已删除数据库 %s" % name)

    # ------------------------------------------------------------------ common
    def _confirm_reset(self, name, options):
        if options["yes"]:
            return
        if not os.isatty(0):
            raise CommandError("--reset 会丢弃全部数据，非交互环境必须同时传 --yes")
        answer = input("即将删除数据库 %s 及其全部数据，输入库名确认: " % name).strip()
        if answer != name:
            raise CommandError("确认失败，已取消")

    def _seed(self):
        from django.contrib.auth.models import User

        try:
            from app.utils.seed_defaults import (
                ensure_default_dfine_models, upgrade_dfine_biz_target_labels,
                upgrade_dfine_labels_to_chinese,
            )
            ensure_default_dfine_models()
            upgrade_dfine_labels_to_chinese()
            upgrade_dfine_biz_target_labels()
        except Exception as error:  # seeding must never block startup
            _say(self.stderr, "默认模型写入失败（可忽略）: %s" % error)

        if User.objects.exists():
            _say(self.stdout, "管理员已存在，跳过初始化")
            return

        username = os.environ.get("CHAOXI_ADMIN_USER") or "admin"
        password = os.environ.get("CHAOXI_ADMIN_PASSWORD")
        generated = not password
        if generated:
            password = secrets.token_urlsafe(12)
        User.objects.create_superuser(username=username, email="", password=password)
        if generated:
            target = os.environ.get("CHAOXI_ADMIN_PASSWORD_FILE") or os.path.join(
                os.environ.get("CHAOXI_RUNTIME_DIR") or ".runtime", "initial-admin.txt")
            path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("username=%s\npassword=%s\n" % (username, password),
                            encoding="utf-8")
            try:
                path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            _say(self.stdout, "已创建管理员 %s，初始密码见 %s" % (username, path))
        else:
            _say(self.stdout, "已创建管理员 %s（密码来自 CHAOXI_ADMIN_PASSWORD）" % username)

    def _report(self):
        from django.db import connection
        vendor = connection.vendor
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM django_migrations")
            applied = cursor.fetchone()[0]
        _say(self.stdout, "ready（%s，%d 项迁移已应用）" % (vendor, applied))
