import logging

from crewai.flow.flow import Flow, start


class WorkerStartupFlow(Flow):
    @start()
    def run_check(self) -> bool:
        return True


class Worker:
    @staticmethod
    def main() -> int:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logger = logging.getLogger(__name__)

        if WorkerStartupFlow(tracing=False).kickoff() is not True:
            logger.error("Worker startup flow returned an unexpected result.")
            return 1

        logger.info("Worker startup flow completed successfully.")
        return 0


if __name__ == "__main__":
    raise SystemExit(Worker.main())
