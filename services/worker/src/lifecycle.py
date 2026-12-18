import logging
from abc import ABC, abstractmethod
from typing import Generic, TypeVar, final


logger = logging.getLogger(__name__)

T = TypeVar("T")


class Lifecycle(ABC, Generic[T]):

    @abstractmethod
    def setup(self) -> None:
        """Prepare resources and execution context."""
        pass

    @abstractmethod
    def run(self) -> T:
        """Perform the main execution logic."""
        pass

    @abstractmethod
    def cleanup(self) -> None:
        """Release execution resources safely."""
        pass

    @final
    def execute(self) -> T:
        """Manage the complete execution lifecycle."""
        try:
            self.setup()
            result = self.run()

        except BaseException:
            try:
                self.cleanup()
            except BaseException:
                logger.exception(
                    "%s cleanup failed",
                    self.__class__.__name__,
                )
            raise

        else:
            self.cleanup()
            return result