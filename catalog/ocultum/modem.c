#define _DEFAULT_SOURCE
#include "modem.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

static int64_t milliseconds(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static void find_port(char *port, size_t size)
{
    char command_line[4096];
    FILE *file = fopen("/proc/cmdline", "r");
    if (file) {
        if (fgets(command_line, sizeof(command_line), file)) {
            const char prefix[] = "ocultum.modem=";
            for (char *arg = strtok(command_line, " \n"); arg; arg = strtok(NULL, " \n")) {
                if (strncmp(arg, prefix, sizeof(prefix) - 1))
                    continue;
                const char *device = arg + sizeof(prefix) - 1;
                if (!strncmp(device, "/dev/", 5) && strlen(device) < size) {
                    strcpy(port, device);
                    break;
                }
            }
        }
        fclose(file);
    }
    if (*port)
        return;

    DIR *ttys = opendir("/sys/class/tty");
    if (!ttys)
        return;
    struct dirent *entry;
    while ((entry = readdir(ttys))) {
        const char *name = entry->d_name;
        size_t length = strlen(name);
        if (strncmp(name, "ttyS", 4) || length + sizeof("/dev/") > size)
            continue;
        char path[512];
        snprintf(path, sizeof(path), "/sys/class/tty/%s/device/of_node/compatible", name);
        file = fopen(path, "rb");
        if (!file)
            continue;
        const char compatible[] = "brcm,bcm2835-aux-uart";
        char actual[sizeof(compatible)];
        bool match = fread(actual, 1, sizeof(actual), file) == sizeof(actual)
            && !memcmp(actual, compatible, sizeof(actual));
        fclose(file);
        if (match) {
            memcpy(port, "/dev/", sizeof("/dev/") - 1);
            memcpy(port + sizeof("/dev/") - 1, name, length + 1);
            break;
        }
    }
    closedir(ttys);
}

static int open_port(const char *path)
{
    int fd = open(path, O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0)
        return -1;
    struct termios mode;
    if (!tcgetattr(fd, &mode) && !ioctl(fd, TIOCEXCL)) {
        cfmakeraw(&mode);
        mode.c_cflag = (mode.c_cflag | CLOCAL | CREAD) & ~(CRTSCTS | HUPCL);
        mode.c_cc[VMIN] = 1;
        mode.c_cc[VTIME] = 0;
        cfsetispeed(&mode, B115200);
        cfsetospeed(&mode, B115200);
        if (!tcsetattr(fd, TCSAFLUSH, &mode))
            return fd;
    }
    close(fd);
    return -1;
}

void modem_close(struct modem *m)
{
    if (m->fd >= 0)
        close(m->fd);
    m->fd = -1;
}

static void disconnect(struct modem *m, int64_t now, const char *notice)
{
    modem_close(m);
    m->port[0] = '\0';
    m->state = MODEM_OFFLINE;
    m->notice = notice;
    m->retry_at = now + 2000;
    m->pending = m->requested = COMMAND_NONE;
    m->line_size = m->output_size = m->sent = m->empty_checks = 0;
    m->discard_line = false;
}

static void queue_command(struct modem *m, enum modem_command command, int64_t now)
{
    const char *text[] = {
        [COMMAND_PROBE] = "AT\r",       [COMMAND_DIAL] = "ATD%s;\r",
        [COMMAND_ANSWER] = "ATA\r",    [COMMAND_HANGUP] = "ATH\r",
        [COMMAND_CALLS] = "AT+CLCC\r",
    };
    if (command == COMMAND_DIAL)
        snprintf(m->output, sizeof(m->output), text[command], m->number);
    else
        strcpy(m->output, text[command]);
    m->output_size = strlen(m->output);
    m->sent = 0;
    m->pending = command;
    m->deadline = now + (command == COMMAND_DIAL || command == COMMAND_ANSWER ? 21000 : 2500);
    if (command == COMMAND_CALLS)
        m->reported_call = MODEM_READY;
}

static void observe_call(struct modem *m, const char *line)
{
    int index, direction, status, mode;
    if (sscanf(line, "+CLCC: %d,%d,%d,%d", &index, &direction, &status, &mode) != 4 || mode != 0)
        return;
    if (status == 0 || status == 1)
        m->reported_call = MODEM_ACTIVE;
    else if (m->reported_call == MODEM_READY && (status == 2 || status == 3))
        m->reported_call = MODEM_DIALING;
    else if (m->reported_call == MODEM_READY && (status == 4 || status == 5))
        m->reported_call = MODEM_RINGING;
}

static void finish_command(struct modem *m, bool ok, int64_t now)
{
    enum modem_command command = m->pending;
    m->pending = COMMAND_NONE;
    m->next_query = now + 1000;
    switch (command) {
    case COMMAND_PROBE:
        if (!ok) {
            disconnect(m, now, "MODEM NOT RESPONDING");
            break;
        }
        m->state = MODEM_READY;
        m->notice = NULL;
        m->next_query = now;
        break;
    case COMMAND_CALLS:
        if (!ok || m->requested != COMMAND_NONE)
            break;
        if (m->reported_call != MODEM_READY) {
            if (m->state != m->reported_call)
                m->notice = NULL;
            m->state = m->reported_call;
            m->empty_checks = 0;
        } else if (m->state != MODEM_READY && ++m->empty_checks >= 2) {
            m->state = MODEM_READY;
            m->notice = "CALL ENDED";
        }
        break;
    case COMMAND_ANSWER:
        if (ok && m->state == MODEM_ANSWERING)
            m->state = MODEM_ACTIVE;
        /* fall through */
    case COMMAND_DIAL:
        if (!ok && m->state != MODEM_ENDING) {
            m->state = MODEM_READY;
            m->notice = "CALL FAILED";
        }
        break;
    case COMMAND_HANGUP:
        m->state = ok ? MODEM_READY : MODEM_ACTIVE;
        m->notice = ok ? "CALL ENDED" : "HANGUP FAILED";
        break;
    case COMMAND_NONE:
        break;
    }
}

static void read_line(struct modem *m, const char *line, int64_t now)
{
    if (!strcmp(line, "RING") || !strncmp(line, "+CRING:", 7)) {
        if (m->state == MODEM_READY || m->state == MODEM_RINGING) {
            m->state = MODEM_RINGING;
            m->notice = NULL;
            m->empty_checks = 0;
        }
    } else if (!strcmp(line, "NO CARRIER") || !strcmp(line, "BUSY") ||
               !strcmp(line, "NO ANSWER") || !strcmp(line, "NO DIALTONE")) {
        if (m->state == MODEM_CONNECTING)
            return;
        m->notice = !strcmp(line, "NO CARRIER") ? "CALL ENDED" :
            !strcmp(line, "BUSY") ? "LINE BUSY" :
            !strcmp(line, "NO ANSWER") ? "NO ANSWER" : "NO DIAL TONE";
        m->state = MODEM_READY;
        m->pending = m->requested = COMMAND_NONE;
        m->output_size = m->sent = 0;
        m->next_query = now + 1000;
    } else if (m->pending == COMMAND_CALLS && !strncmp(line, "+CLCC:", 6)) {
        observe_call(m, line);
    } else if (m->pending != COMMAND_NONE) {
        if (!strcmp(line, "OK"))
            finish_command(m, true, now);
        else if (!strcmp(line, "ERROR") || !strncmp(line, "+CME ERROR:", 11))
            finish_command(m, false, now);
    }
}

static bool transient_error(void)
{
    return errno == EAGAIN || errno == EINTR;
}

static bool exchange(struct modem *m, int64_t now)
{
    if (m->sent < m->output_size) {
        ssize_t count = write(m->fd, m->output + m->sent, m->output_size - m->sent);
        if (count < 0 && !transient_error())
            return false;
        if (count > 0)
            m->sent += (size_t)count;
    }
    char buffer[256];
    ssize_t size = read(m->fd, buffer, sizeof(buffer));
    if (size <= 0)
        return size < 0 && transient_error();
    for (ssize_t i = 0; i < size && m->fd >= 0; i++) {
        char c = buffer[i];
        if (c == '\r' || c == '\n') {
            if (!m->discard_line && m->line_size) {
                m->line[m->line_size] = '\0';
                read_line(m, m->line, now);
            }
            m->discard_line = false;
            m->line_size = 0;
        } else if (m->line_size < sizeof(m->line) - 1) {
            m->line[m->line_size++] = c;
        } else {
            m->discard_line = true;
        }
    }
    return true;
}

bool modem_update(struct modem *m)
{
    if (!m->started)
        return false;
    enum modem_state previous = m->state;
    const char *notice = m->notice;
    int64_t now = milliseconds();
    if (m->fd < 0 && now >= m->retry_at) {
        find_port(m->port, sizeof(m->port));
        m->fd = open_port(m->port);
        if (m->fd >= 0) {
            m->state = MODEM_CONNECTING;
            queue_command(m, COMMAND_PROBE, now);
        } else {
            disconnect(m, now, NULL);
        }
    }
    if (m->fd >= 0 && !exchange(m, now))
        disconnect(m, now, "MODEM DISCONNECTED");
    if (m->fd >= 0 && m->pending != COMMAND_NONE && now >= m->deadline) {
        if (m->requested == COMMAND_HANGUP)
            m->pending = COMMAND_NONE;
        else
            disconnect(m, now, "MODEM NOT RESPONDING");
    }
    if (m->fd >= 0 && m->pending == COMMAND_NONE) {
        if (m->requested != COMMAND_NONE) {
            queue_command(m, m->requested, now);
            m->requested = COMMAND_NONE;
        } else if (now >= m->next_query) {
            queue_command(m, COMMAND_CALLS, now);
        }
    }
    return m->state != previous || m->notice != notice;
}

bool modem_number_valid(const char *number)
{
    const char *digits = number + (*number == '+');
    return *digits && strlen(number) < MODEM_NUMBER_SIZE && digits[strspn(digits, "0123456789")] == '\0';
}

bool modem_dial(struct modem *m, const char *number)
{
    if (m->state != MODEM_READY || !modem_number_valid(number))
        return false;
    strcpy(m->number, number);
    m->requested = COMMAND_DIAL;
    m->state = MODEM_DIALING;
    m->notice = NULL;
    m->empty_checks = 0;
    return true;
}

bool modem_answer(struct modem *m)
{
    if (m->state != MODEM_RINGING)
        return false;
    m->requested = COMMAND_ANSWER;
    m->state = MODEM_ANSWERING;
    m->notice = NULL;
    m->empty_checks = 0;
    return true;
}

bool modem_can_hangup(const struct modem *m)
{
    return m->state == MODEM_DIALING || m->state == MODEM_RINGING ||
        m->state == MODEM_ANSWERING || m->state == MODEM_ACTIVE;
}

bool modem_hangup(struct modem *m)
{
    if (!modem_can_hangup(m))
        return false;
    if (m->pending == COMMAND_DIAL || m->pending == COMMAND_ANSWER)
        m->deadline = milliseconds() + 1000;
    m->requested = COMMAND_HANGUP;
    m->state = MODEM_ENDING;
    m->notice = NULL;
    return true;
}

const char *modem_status(const struct modem *m)
{
    const char *labels[] = {
        [MODEM_OFFLINE] = "MODEM NOT FOUND", [MODEM_CONNECTING] = "CONNECTING MODEM",
        [MODEM_READY] = "MODEM READY",      [MODEM_DIALING] = "DIALING",
        [MODEM_RINGING] = "INCOMING CALL",  [MODEM_ANSWERING] = "ANSWERING",
        [MODEM_ACTIVE] = "IN CALL",        [MODEM_ENDING] = "ENDING CALL",
    };
    return m->notice ? m->notice : labels[m->state];
}
