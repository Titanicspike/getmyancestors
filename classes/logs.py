# Logging for getmyancestors
#
# Every message goes through a single Log object: the session writes request
# and throttling lines, the tree writes progress lines, the command line and
# the GUI write phase lines. The Log formats each line once, then hands it to
# the sinks that asked for it (console, log file, GUI text widget), so the
# same message can be shown at different levels in different places and a
# quiet console does not mean a quiet log file.
#
# Levels are plain integers ordered TRACE < DEBUG < INFO < WARNING < ERROR, so
# the command line can walk up and down that ladder with -v and -q.

import sys
import threading
import time

TRACE = 5
DEBUG = 10
INFO = 20
WARNING = 30
ERROR = 40

LEVEL_NAMES = {
    TRACE: "TRACE",
    DEBUG: "DEBUG",
    INFO: "INFO",
    WARNING: "WARNING",
    ERROR: "ERROR",
}

# the -q / -v ladder, quietest first
LEVELS = [ERROR, WARNING, INFO, DEBUG, TRACE]
DEFAULT_STEP = LEVELS.index(INFO)


class Log:
    """A thread-safe logger that can fan a message out to several sinks

    Downloads run on up to eight threads, so every method here is safe to call
    from any of them.

    :param stream: file object for the console lines, or None for no console
        output (default sys.stderr)
    :param logfile: a file object that receives every line whatever the
        console verbosity, so -q does not throw away the details
    :param level: the console verbosity (default INFO)
    """

    def __init__(self, stream=sys.stderr, logfile=None, level=INFO):
        self.stream = stream
        self.logfile = logfile
        self.level = level
        self.counts = dict.fromkeys(LEVEL_NAMES, 0)
        self.started = time.time()
        self._sinks = []
        self._lock = threading.Lock()
        self._out_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # configuration
    # ------------------------------------------------------------------ #

    def set_verbosity(self, verbose=0, quiet=0):
        """set the console verbosity from a number of -v and a number of -q
        :return: the resulting level
        """
        step = DEFAULT_STEP + (verbose or 0) - (quiet or 0)
        self.level = LEVELS[max(0, min(len(LEVELS) - 1, step))]
        return self.level

    def add_sink(self, sink, level=TRACE):
        """register a callable taking (level, formatted line), and return it so
        that it can be removed later. A sink is only called for messages at or
        above its own level, which lets the GUI stay quiet on TRACE spam while
        the log file keeps everything.
        """
        with self._lock:
            self._sinks.append((level, sink))
        return sink

    def remove_sink(self, sink):
        """unregister a sink added with add_sink"""
        with self._lock:
            self._sinks = [s for s in self._sinks if s[1] is not sink]

    # ------------------------------------------------------------------ #
    # output
    # ------------------------------------------------------------------ #

    def _format(self, level, text):
        stamp = time.strftime("%H:%M:%S")
        if level >= WARNING:
            return "[%s] %s: %s" % (stamp, LEVEL_NAMES[level], text)
        return "[%s] %s" % (stamp, text)

    @staticmethod
    def _write(handle, line):
        """write one line, ignoring a stream that was closed under us"""
        try:
            handle.write(line + "\n")
            # a log is most useful when the run goes wrong, and a crash would
            # otherwise lose whatever is still sitting in the buffer
            handle.flush()
        except (OSError, ValueError):
            pass

    def log(self, level, text):
        """record a message and pass it to every interested sink"""
        if not text:
            return
        text = str(text)
        with self._lock:
            self.counts[level] = self.counts.get(level, 0) + 1
            line = self._format(level, text)
            console = self.stream if level >= self.level else None
            logfile = self.logfile
            sinks = [s for s in self._sinks if level >= s[0]]
        # writing and calling sinks happen outside the lock: they can block,
        # and one failing sink must not stop the others
        if console is not None:
            with self._out_lock:
                self._write(console, line)
        if logfile is not None:
            with self._out_lock:
                self._write(logfile, line)
        for _, sink in sinks:
            try:
                sink(level, line)
            except Exception:  # pylint: disable=broad-except
                # a broken display must not take the download down with it
                pass

    def trace(self, text):
        """very detailed: one line per response"""
        self.log(TRACE, text)

    def debug(self, text):
        """detailed: one line per request"""
        self.log(DEBUG, text)

    def info(self, text):
        """progress: which phase we are in, and what it produced"""
        self.log(INFO, text)

    def warning(self, text):
        """something was skipped or retried, but the run carries on"""
        self.log(WARNING, text)

    def error(self, text):
        """something the user needs to know about"""
        self.log(ERROR, text)

    # ------------------------------------------------------------------ #
    # reporting
    # ------------------------------------------------------------------ #

    def problems(self):
        """the number of warnings and errors seen so far"""
        return self.counts.get(WARNING, 0), self.counts.get(ERROR, 0)

    def summary(self):
        """a count of the problems seen, or '' when there were none"""
        warnings, errors = self.problems()
        if not (warnings or errors):
            return ""
        parts = []
        if warnings:
            parts.append("%s warning(s)" % warnings)
        if errors:
            parts.append("%s error(s)" % errors)
        return " and ".join(parts)
