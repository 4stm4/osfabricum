#ifndef OCULTUM_MODEM_H
#define OCULTUM_MODEM_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum { MODEM_NUMBER_SIZE = 21 };

enum modem_state {
    MODEM_OFFLINE, MODEM_CONNECTING, MODEM_READY, MODEM_DIALING,
    MODEM_RINGING, MODEM_ANSWERING, MODEM_ACTIVE, MODEM_ENDING,
};

enum modem_command {
    COMMAND_NONE, COMMAND_PROBE, COMMAND_DIAL, COMMAND_ANSWER, COMMAND_HANGUP, COMMAND_CALLS,
};

struct modem {
    int fd;
    bool started, discard_line;
    enum modem_state state, reported_call;
    enum modem_command pending, requested;
    const char *notice;
    char port[128], number[MODEM_NUMBER_SIZE], line[128], output[MODEM_NUMBER_SIZE + 5];
    size_t line_size, output_size, sent;
    unsigned empty_checks;
    int64_t deadline, next_query, retry_at;
};

void modem_close(struct modem *m);
bool modem_update(struct modem *m);
bool modem_dial(struct modem *m, const char *number);
bool modem_answer(struct modem *m);
bool modem_hangup(struct modem *m);
bool modem_number_valid(const char *number);
bool modem_can_hangup(const struct modem *m);
const char *modem_status(const struct modem *m);

#endif
