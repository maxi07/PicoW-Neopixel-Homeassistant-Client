"""Power-loss-safe storage of the normal LED state and restore preference."""
import json
import os
from logger import Logger

logger = Logger("StateStore")


class StateStore:
    def __init__(self, path="state.json", enabled=True):
        self.path = path
        self.enabled = enabled
        self._document = None
        try:
            with open(path, "r") as file:
                document = json.load(file)
            if (
                not isinstance(document, dict)
                or type(document.get("restore_last_state")) is not bool
                or "state" not in document
                or not isinstance(document.get("state"), (dict, type(None)))
            ):
                raise ValueError("Invalid saved state document")
            self.enabled = document["restore_last_state"]
            self._document = document
        except OSError as error:
            if not error.args or error.args[0] != 2:
                logger.error("Failed to load saved state: {}".format(error))
        except ValueError as error:
            logger.error("Invalid saved state: {}".format(error))

    def restore(self, controller):
        """Restore only after WiFi has connected; never restore boot indicators."""
        if not self.enabled or self._document is None or self._document["state"] is None:
            return False
        try:
            controller.restore_persistent_state(self._document["state"])
        except (KeyError, TypeError, ValueError) as error:
            logger.error("Cannot restore saved LED state: {}".format(error))
            return False
        logger.info("Restored last LED state")
        return True

    def save(self, controller, enabled=None):
        """Commit changed state before acknowledging a control command."""
        enabled = self.enabled if enabled is None else enabled
        document = {
            "restore_last_state": enabled,
            "state": controller.get_persistent_state() if enabled else None,
        }
        if document == self._document:
            return
        temporary = self.path + ".tmp"
        with open(temporary, "w") as file:
            json.dump(document, file)
        os.sync()
        os.rename(temporary, self.path)
        os.sync()
        self._document = document
        self.enabled = enabled
