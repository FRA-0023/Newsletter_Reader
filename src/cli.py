import argparse
import logging
import sys
from pathlib import Path

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import EnvSettings, GlobalRuntimeConfig, load_yaml_config
from src.adapters.email_notifier import EmailNotifier
from src.adapters.gemini_client import GeminiClient, QuotaExhaustedError
from src.adapters.imap_client import ImapClient
from src.adapters.notion_client import NotionClientAdapter
from src.adapters.sqlite_store import SQLiteStore
from src.core.engine import NewsletterEngine
from src.daemon import run_daemon_loop


def _build_adapters(global_cfg: GlobalRuntimeConfig, env: EnvSettings) -> dict:
    """Composition root helper that constructs adapter instances for core services."""
    return {
        "imap_client": ImapClient(
            username=env.GMAIL_USER,
            password=env.GMAIL_APP_PASSWORD,
            host=global_cfg.imap_server,
            port=global_cfg.imap_port,
        ),
        "gemini_client": GeminiClient(api_key=env.GEMINI_API_KEY) if env.GEMINI_API_KEY else None,
        "notion_client": NotionClientAdapter(token=env.NOTION_TOKEN) if env.NOTION_TOKEN else None,
        "email_notifier": EmailNotifier(
            username=env.GMAIL_USER,
            password=env.GMAIL_APP_PASSWORD,
            smtp_server=global_cfg.smtp_server,
            smtp_port=global_cfg.smtp_port,
        ),
    }


def setup_logger(level_name: str = "INFO") -> None:
    handlers: list[logging.Handler] = []
    if sys.stdout is not None:
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8")
            except Exception:
                pass
        handlers.append(logging.StreamHandler(sys.stdout))

    # Persistent file logger in data/app.log (vital for headless / pythonw.exe Task Scheduler execution)
    log_dir = PROJECT_ROOT / "data"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "app.log"
    from logging.handlers import RotatingFileHandler
    handlers.append(
        RotatingFileHandler(
            log_file,
            maxBytes=5_000_000,
            backupCount=3,
            encoding="utf-8",
        )
    )

    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] (%(name)s) %(message)s",
        handlers=handlers,
        force=True,
    )


def cmd_validate_config(args) -> int:
    setup_logger("INFO")
    logger = logging.getLogger("cli.validate")
    logger.info("Validating configuration...")

    try:
        config = load_yaml_config()
        logger.info(f"Loaded YAML configuration version: {config.version}")
        logger.info(f"Registered domains: {len(config.domains)}")

        for d in config.domains:
            logger.info(f"Checking domain: [{d.id}] '{d.display_name}'")
            # Check prompt template exists
            tmpl_path = PROJECT_ROOT / d.ai.prompt_template
            if not tmpl_path.exists():
                logger.error(f"  [ERROR] Template not found: {tmpl_path}")
                return 1
            logger.info(f"  [OK] Template found: {d.ai.prompt_template}")
            logger.info(f"  [OK] Schedule: {d.schedule.cron} ({d.schedule.timezone})")
            logger.info(f"  [OK] Filter: {d.filter.sender}")
            logger.info(f"  [OK] Schema: {d.ai.schema_type}")

        logger.info("All configuration checks PASSED successfully.")
        return 0
    except Exception as e:
        logger.critical(f"Configuration validation failed: {e}", exc_info=True)
        return 1


def cmd_run(args) -> int:
    env = EnvSettings()
    setup_logger(env.LOG_LEVEL)
    logger = logging.getLogger("cli.run")

    config = load_yaml_config()
    store = SQLiteStore(config.global_.db_path)

    target_domains = []
    if args.domain:
        matched = [d for d in config.domains if d.id == args.domain]
        if not matched:
            logger.error(f"Domain '{args.domain}' not found in configuration.")
            store.close()
            return 1
        target_domains = matched
    else:
        target_domains = [d for d in config.domains if d.enabled]

    total_processed = 0
    try:
        adapters = _build_adapters(config.global_, env)
        engine = NewsletterEngine(config.global_, env, store, **adapters)
        for d in target_domains:
            count = engine.process_domain(
                d,
                dry_run=args.dry_run,
                include_seen=args.include_seen,
                limit=args.limit,
            )
            total_processed += count
        logger.info(f"Run completed. Total emails processed: {total_processed}")
        return 0
    except QuotaExhaustedError as e:
        logger.critical(f"\n[FATAL] {e}\nEsecuzione terminata. Riprova quando la quota sara disponibile o aggiorna la chiave API.")
        return 2
    finally:
        store.close()


def cmd_daemon(args) -> int:
    env = EnvSettings()
    setup_logger(env.LOG_LEVEL)
    return run_daemon_loop()


def cmd_daily_briefing(args) -> int:
    from src.core.daily_briefing import DailyBriefingService

    env = EnvSettings()
    setup_logger(env.LOG_LEVEL)
    logger = logging.getLogger("cli.daily_briefing")

    config = load_yaml_config()
    store = SQLiteStore(config.global_.db_path)
    try:
        adapters = _build_adapters(config.global_, env)
        service = DailyBriefingService(
            config.global_,
            env,
            store,
            config,
            gemini_client=adapters["gemini_client"],
            notion_client=adapters["notion_client"],
            email_notifier=adapters["email_notifier"],
        )
        success = service.generate_and_send(
            target_date=args.date,
            dry_run=args.dry_run,
            recipient_override=args.recipient,
        )
        if success:
            logger.info("Daily Briefing generated and processed successfully.")
            return 0
        else:
            logger.warning("Daily Briefing skipped (no records found for date or generation failed).")
            return 0
    except QuotaExhaustedError as e:
        logger.critical(f"\n[FATAL] {e}\nEsecuzione terminata.")
        return 2
    except Exception as e:
        logger.error(f"Daily Briefing failed: {e}", exc_info=True)
        return 1
    finally:
        store.close()


def cmd_reprocess_past(args) -> int:
    from src.core.reprocessor import NewsletterReprocessor

    env = EnvSettings()
    setup_logger(env.LOG_LEVEL)
    logger = logging.getLogger("cli.reprocess")

    config = load_yaml_config()
    store = SQLiteStore(config.global_.db_path)
    try:
        adapters = _build_adapters(config.global_, env)
        reprocessor = NewsletterReprocessor(
            config,
            env,
            store,
            imap_client=adapters["imap_client"],
            gemini_client=adapters["gemini_client"],
            notion_client=adapters["notion_client"],
        )
        count = reprocessor.reprocess_records(
            domain_id=args.domain,
            limit=args.limit,
            dry_run=args.dry_run,
            delay_seconds=args.delay,
        )
        logger.info(f"Reprocess run finished. Processed {count} records.")
        return 0
    except QuotaExhaustedError as e:
        logger.critical(f"\n[FATAL] {e}\nEsecuzione terminata per esaurimento quota.")
        return 2
    except Exception as e:
        logger.error(f"Reprocess run failed: {e}", exc_info=True)
        return 1
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Newsletter_Reader: Unified Headless Newsletter Processing Engine"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # validate-config
    sub_val = subparsers.add_parser("validate-config", help="Validate domains.yaml and templates")
    sub_val.set_defaults(func=cmd_validate_config)

    # run
    sub_run = subparsers.add_parser("run", help="Run domain processing")
    sub_run.add_argument("--domain", "-d", help="ID of domain to process (e.g. crypto, world_population)")
    sub_run.add_argument("--dry-run", action="store_true", help="Execute without Notion write or Gmail flag")
    sub_run.add_argument("--include-seen", action="store_true", help="Include already-read emails (for initial backfill/import)")
    sub_run.add_argument("--limit", "-n", type=int, default=None, help="Limit number of latest emails to fetch")
    sub_run.set_defaults(func=cmd_run)

    # daily-briefing
    sub_briefing = subparsers.add_parser("daily-briefing", help="Generate and send daily cumulative executive briefing")
    sub_briefing.add_argument("--date", help="Target date YYYY-MM-DD (defaults to today)")
    sub_briefing.add_argument("--dry-run", action="store_true", help="Synthesize and preview without sending email")
    sub_briefing.add_argument("--recipient", help="Override recipient email address")
    sub_briefing.set_defaults(func=cmd_daily_briefing)

    # daemon
    sub_daemon = subparsers.add_parser("daemon", help="Run persistent APScheduler daemon")
    sub_daemon.set_defaults(func=cmd_daemon)

    # reprocess-past
    sub_reprocess = subparsers.add_parser(
        "reprocess-past",
        help="Reprocess historical emails to original language (English/Italian) and update Notion & SQLite",
    )
    sub_reprocess.add_argument(
        "--domain",
        "-d",
        default="all",
        help="Domain ID to reprocess, or 'all' for every domain marked reprocessable in YAML",
    )
    sub_reprocess.add_argument(
        "--limit",
        "-n",
        type=int,
        default=None,
        help="Limit number of emails to reprocess",
    )
    sub_reprocess.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate extraction without writing to Notion or SQLite",
    )
    sub_reprocess.add_argument(
        "--delay",
        type=float,
        default=4.0,
        help="Delay in seconds between API calls to respect Gemini RPM rate limit",
    )
    sub_reprocess.set_defaults(func=cmd_reprocess_past)

    args = parser.parse_args()
    exit_code = args.func(args)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
