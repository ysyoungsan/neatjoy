import logging
from os import getenv

from backend_core.database import check_database, create_database_engine
from crewai.flow.flow import Flow, start
from sqlalchemy.exc import SQLAlchemyError


class WorkerStartupFlow(Flow):
    @start()
    def run_check(self) -> bool:
        try:
            engine = create_database_engine(getenv("DATABASE_URL", ""))
            try:
                check_database(engine)
            finally:
                engine.dispose()
        except SQLAlchemyError:
            return False

        return True


class Worker:
    @staticmethod
    def main() -> int:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logger = logging.getLogger(__name__)

        if WorkerStartupFlow(tracing=False).kickoff() is not True:
            logger.error(
                "Worker database check failed. Check DATABASE_URL and PostgreSQL availability."
            )
            return 1

        logger.info("Worker startup flow completed successfully. PostgreSQL connection verified.")
        return 0


if __name__ == "__main__":
    raise SystemExit(Worker.main())
