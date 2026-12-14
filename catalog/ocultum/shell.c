#define _DEFAULT_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/fb.h>
#include <linux/input.h>
#include <linux/kd.h>
#include <linux/vt.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <unistd.h>

#include "modem.h"

enum { MARGIN = 24, ROW = 26, MAX_FILES = 128, INPUT_SLOTS = 16 };
enum page { SYSTEM, FILES, PHONE, PAGE_COUNT };

struct screen {
    unsigned char *pixels;
    struct fb_var_screeninfo var;
    struct fb_fix_screeninfo fix;
    int width, height;
    size_t stride, bytes;
};

struct entry {
    char name[NAME_MAX + 1];
    bool directory;
};

struct desktop {
    enum page page;
    char path[PATH_MAX];
    struct entry entries[MAX_FILES];
    int count, selected, first;
    int x, y;
    char number[MODEM_NUMBER_SIZE];
    struct modem modem;
};

struct pointer_axes {
    struct input_absinfo x, y;
    bool left;
};

/* Original five by seven bitmap font. Each byte is one row. */
static const uint8_t glyphs[128][7] = {
    ['A']={14,17,17,31,17,17,17}, ['B']={30,17,17,30,17,17,30},
    ['C']={14,17,16,16,16,17,14}, ['D']={30,17,17,17,17,17,30},
    ['E']={31,16,16,30,16,16,31}, ['F']={31,16,16,30,16,16,16},
    ['G']={14,17,16,23,17,17,14}, ['H']={17,17,17,31,17,17,17},
    ['I']={14,4,4,4,4,4,14},     ['J']={7,2,2,2,18,18,12},
    ['K']={17,18,20,24,20,18,17}, ['L']={16,16,16,16,16,16,31},
    ['M']={17,27,21,21,17,17,17}, ['N']={17,25,21,19,17,17,17},
    ['O']={14,17,17,17,17,17,14}, ['P']={30,17,17,30,16,16,16},
    ['Q']={14,17,17,17,21,18,13}, ['R']={30,17,17,30,20,18,17},
    ['S']={15,16,16,14,1,1,30},   ['T']={31,4,4,4,4,4,4},
    ['U']={17,17,17,17,17,17,14}, ['V']={17,17,17,17,17,10,4},
    ['W']={17,17,17,21,21,21,10}, ['X']={17,17,10,4,10,17,17},
    ['Y']={17,17,10,4,4,4,4},     ['Z']={31,1,2,4,8,16,31},
    ['0']={14,17,19,21,25,17,14}, ['1']={4,12,4,4,4,4,14},
    ['2']={14,17,1,2,4,8,31},     ['3']={30,1,1,14,1,1,30},
    ['4']={2,6,10,18,31,2,2},     ['5']={31,16,16,30,1,1,30},
    ['6']={14,16,16,30,17,17,14}, ['7']={31,1,2,4,8,8,8},
    ['8']={14,17,17,14,17,17,14}, ['9']={14,17,17,15,1,1,14},
    ['-']={0,0,0,14,0,0,0},      ['_']={0,0,0,0,0,0,31},
    ['+']={0,4,4,31,4,4,0},
    ['.']={0,0,0,0,0,6,6},       [':']={0,6,6,0,6,6,0},
    ['/']={1,1,2,4,8,16,16},     ['>']={16,8,4,2,4,8,16},
    ['<']={1,2,4,8,4,2,1},       ['?']={14,17,1,2,4,0,4},
};

static volatile sig_atomic_t quit;

static void stop(int signal_number)
{
    (void)signal_number;
    quit = 1;
}

static int clamp(int value, int low, int high)
{
    return value < low ? low : (value > high ? high : value);
}

static uint32_t channel(unsigned value, struct fb_bitfield format)
{
    return ((value * ((1u << format.length) - 1u) + 127) / 255) << format.offset;
}

static void rect(const struct screen *s, int x, int y, int w, int h, uint32_t color)
{
    int x2 = clamp(x + w, 0, s->width), y2 = clamp(y + h, 0, s->height);
    uint32_t pixel = channel((color >> 16) & 255u, s->var.red)
                   | channel((color >> 8) & 255u, s->var.green)
                   | channel(color & 255u, s->var.blue);
    x = clamp(x, 0, s->width);
    y = clamp(y, 0, s->height);
    for (int row = y; row < y2; row++) {
        unsigned char *out = s->pixels + (size_t)row * s->stride + (size_t)x * s->bytes;
        for (int col = x; col < x2; col++, out += s->bytes)
            memcpy(out, &pixel, s->bytes);
    }
}

static void text(const struct screen *s, int x, int y, int scale, uint32_t color, const char *label)
{
    for (; *label && x + 5 * scale <= s->width - MARGIN; label++, x += 6 * scale) {
        int c = toupper((unsigned char)*label);
        const uint8_t *glyph = glyphs[c < 128 ? c : '?'];
        for (int row = 0; row < 7; row++)
            for (int col = 0; col < 5; col++)
                if (glyph[row] & (16 >> col))
                    rect(s, x + col * scale, y + row * scale, scale, scale, color);
    }
}

static int compare_entries(const void *left, const void *right)
{
    const struct entry *a = left, *b = right;
    if (a->directory != b->directory)
        return a->directory ? -1 : 1;
    return strcmp(a->name, b->name);
}

static void read_directory(struct desktop *d)
{
    d->count = d->selected = d->first = 0;
    DIR *dir = opendir(d->path);
    if (!dir)
        return;
    struct dirent *item;
    while (d->count < MAX_FILES && (item = readdir(dir))) {
        if (!strcmp(item->d_name, ".") || !strcmp(item->d_name, ".."))
            continue;
        struct entry *entry = &d->entries[d->count++];
        snprintf(entry->name, sizeof(entry->name), "%s", item->d_name);
        entry->directory = item->d_type == DT_DIR;
        if (item->d_type == DT_UNKNOWN) {
            struct stat info;
            entry->directory = !fstatat(dirfd(dir), item->d_name, &info, AT_SYMLINK_NOFOLLOW)
                && S_ISDIR(info.st_mode);
        }
    }
    closedir(dir);
    qsort(d->entries, (size_t)d->count, sizeof(d->entries[0]), compare_entries);
}

static void visit_parent(struct desktop *d)
{
    char *end = strrchr(d->path, '/');
    if (!end)
        return;
    end[end == d->path] = '\0';
    read_directory(d);
}

static void visit_selected(struct desktop *d)
{
    if (!d->count || !d->entries[d->selected].directory)
        return;
    char next[PATH_MAX];
    int count = snprintf(next, sizeof(next), "%s%s%s", d->path, d->path[1] ? "/" : "",
                         d->entries[d->selected].name);
    if (count < 0 || (size_t)count >= sizeof(next))
        return;
    memcpy(d->path, next, (size_t)count + 1);
    read_directory(d);
}

static int rows(const struct screen *s)
{
    return clamp((s->height - 200) / ROW, 1, MAX_FILES);
}

static void select_entry(struct desktop *d, int direction, int visible)
{
    if (!d->count)
        return;
    d->selected = clamp(d->selected + direction, 0, d->count - 1);
    if (d->selected < d->first)
        d->first = d->selected;
    if (d->selected >= d->first + visible)
        d->first = d->selected - visible + 1;
}

static void memory_line(char *line, size_t size)
{
    FILE *file = fopen("/proc/meminfo", "r");
    char buffer[128];
    unsigned long ram = 0;
    if (file) {
        while (fgets(buffer, sizeof(buffer), file))
            if (sscanf(buffer, "MemTotal: %lu kB", &ram) == 1)
                break;
        fclose(file);
    }
    snprintf(line, size, "RAM USABLE: %lu MIB", ram / 1024);
}

enum { PHONE_COLUMNS = 4, PHONE_ROWS = 4, DIAL_BUTTON = 3, ANSWER_BUTTON = 7,
       HANGUP_BUTTON = 11, PLUS_BUTTON = 12, DELETE_BUTTON = 14 };

static const char *const phone_keys[PHONE_ROWS][PHONE_COLUMNS] = {
    {"1", "2", "3", "CALL"},
    {"4", "5", "6", "ANSWER"},
    {"7", "8", "9", "END"},
    {"+", "0", "DEL", NULL},
};

struct phone_layout {
    int top, column_width, row_height, scale;
};

static struct phone_layout phone_layout(const struct screen *s)
{
    int scale = s->height < 320 || s->width < 400 ? 1 : 2;
    int top = scale == 1 ? 171 : 197;
    return (struct phone_layout){
        .top = top,
        .column_width = clamp((s->width - 2 * MARGIN) / PHONE_COLUMNS, 1, 105),
        .row_height = clamp((s->height - top - 7) / PHONE_ROWS, 14, 46),
        .scale = scale,
    };
}

static int tab_width(const struct screen *s)
{
    return clamp((s->width - 2 * MARGIN) / PAGE_COUNT - 10, 1, 100);
}

static void show_page(struct desktop *d, enum page page)
{
    d->page = page;
    if (page == PHONE)
        d->modem.started = true;
}

static bool button_enabled(const struct desktop *d, int button)
{
    switch (button) {
    case DIAL_BUTTON: return d->modem.state == MODEM_READY && modem_number_valid(d->number);
    case ANSWER_BUTTON: return d->modem.state == MODEM_RINGING;
    case HANGUP_BUTTON: return modem_can_hangup(&d->modem);
    case PLUS_BUTTON: return !d->number[0];
    case DELETE_BUTTON: return d->number[0] != '\0';
    default: return true;
    }
}

static bool phone_entry(struct desktop *d, char key)
{
    size_t length = strlen(d->number);
    if (key == '\b' && length) {
        d->number[length - 1] = '\0';
        return true;
    }
    if (length < sizeof(d->number) - 1 &&
        ((key >= '0' && key <= '9') || (key == '+' && !length))) {
        d->number[length] = key;
        d->number[length + 1] = '\0';
        return true;
    }
    return false;
}

static void press_phone_button(struct desktop *d, int row, int col)
{
    const char *label = phone_keys[row][col];
    if (!label)
        return;
    int button = row * PHONE_COLUMNS + col;
    switch (button) {
    case DIAL_BUTTON: modem_dial(&d->modem, d->number); break;
    case ANSWER_BUTTON: modem_answer(&d->modem); break;
    case HANGUP_BUTTON: modem_hangup(&d->modem); break;
    case DELETE_BUTTON: phone_entry(d, '\b'); break;
    default: phone_entry(d, label[0]); break;
    }
}

static void render_phone(const struct screen *s, const struct desktop *d)
{
    const struct phone_layout layout = phone_layout(s);
    text(s, MARGIN + 8, 141, 2, 0xe5f1e8, d->number[0] ? d->number : "ENTER NUMBER");
    text(s, MARGIN + 8, layout.scale == 1 ? 158 : 169, layout.scale, 0x82d9aa,
         modem_status(&d->modem));
    for (int row = 0; row < PHONE_ROWS; row++) {
        for (int col = 0; col < PHONE_COLUMNS; col++) {
            const char *label = phone_keys[row][col];
            if (!label)
                continue;
            int button = row * PHONE_COLUMNS + col;
            bool enabled = button_enabled(d, button);
            uint32_t background = 0x253b3e;
            if (enabled && (button == DIAL_BUTTON || button == ANSWER_BUTTON))
                background = 0x386759;
            else if (enabled && button == HANGUP_BUTTON)
                background = 0x8c4545;
            int x = MARGIN + col * layout.column_width, y = layout.top + row * layout.row_height;
            int width = layout.column_width - 5, height = layout.row_height - 3;
            rect(s, x, y, width, height, background);
            int label_width = ((int)strlen(label) * 6 - 1) * layout.scale;
            text(s, x + (width - label_width) / 2, y + (height - 7 * layout.scale) / 2,
                 layout.scale, enabled ? 0xe5f1e8 : 0x9eb6ad, label);
        }
    }
}

static void render(const struct screen *s, const struct desktop *d)
{
    const uint32_t ink = 0xe5f1e8, accent = 0x82d9aa, muted = 0x9eb6ad;
    const char *tabs[PAGE_COUNT] = {"SYSTEM", "FILES", "PHONE"};
    int card = s->width - 2 * MARGIN;
    rect(s, 0, 0, s->width, s->height, 0x101d20);
    rect(s, 0, 0, s->width, 70, 0x17292b);
    rect(s, 0, 68, s->width, 2, 0x386759);
    text(s, MARGIN, 25, 3, ink, "OCULTUM");

    int width = tab_width(s);
    for (int i = 0; i < PAGE_COUNT; i++) {
        bool selected = d->page == (enum page)i;
        int left = MARGIN + i * (width + 10);
        int label_width = (int)strlen(tabs[i]) * 12 - 2;
        rect(s, left, 84, width, 38, selected ? accent : 0x253b3e);
        text(s, left + (width - label_width) / 2, 96, 2, selected ? 0x10241d : ink, tabs[i]);
    }
    rect(s, MARGIN, 138, card, s->height - 175, 0x17292b);
    if (d->page == SYSTEM) {
        struct utsname info;
        char line[128];
        text(s, MARGIN + 14, 155, 2, accent, "SYSTEM INFORMATION");
        if (!uname(&info)) {
            snprintf(line, sizeof(line), "LINUX %s", info.release);
            text(s, MARGIN + 14, 190, 2, ink, line);
        }
        memory_line(line, sizeof(line));
        text(s, MARGIN + 14, 219, 2, ink, line);
        text(s, MARGIN, s->height - 24, 1, muted, "TAB SWITCHES VIEWS");
    } else if (d->page == FILES) {
        rect(s, MARGIN + 8, 148, 24, 23, 0x253b3e);
        text(s, MARGIN + 14, 152, 2, accent, "<");
        text(s, MARGIN + 44, 152, 2, accent, d->path);
        for (int n = 0; n < rows(s) && d->first + n < d->count; n++) {
            int index = d->first + n, y = 179 + n * ROW;
            bool selected = index == d->selected;
            if (selected)
                rect(s, MARGIN + 6, y - 4, card - 12, 23, 0x305346);
            text(s, MARGIN + 14, y, 2, accent, d->entries[index].directory ? ">" : ".");
            text(s, MARGIN + 34, y, 2, ink, d->entries[index].name);
        }
        text(s, MARGIN, s->height - 24, 1, muted, "ENTER OPENS FOLDERS  BACKSPACE GOES BACK");
    } else {
        render_phone(s, d);
    }
    rect(s, d->x + 1, d->y + 1, 3, 13, 0x080f10);
    rect(s, d->x, d->y, 2, 12, 0xf3fff5);
    rect(s, d->x, d->y, 9, 2, 0xf3fff5);
}

static bool handle_key(struct desktop *d, const struct screen *s, unsigned key)
{
    switch (key) {
    case KEY_TAB:
    case KEY_RIGHT:
        show_page(d, (d->page + 1) % PAGE_COUNT);
        return true;
    case KEY_LEFT:
        show_page(d, (d->page + PAGE_COUNT - 1) % PAGE_COUNT);
        return true;
    case KEY_ESC:
        if (d->page == PHONE && modem_hangup(&d->modem))
            return true;
        show_page(d, SYSTEM);
        return true;
    default:
        break;
    }
    if (d->page == PHONE) {
        const unsigned keypad[] = {KEY_KP0, KEY_KP1, KEY_KP2, KEY_KP3, KEY_KP4, KEY_KP5,
                                   KEY_KP6, KEY_KP7, KEY_KP8, KEY_KP9};
        if (key >= KEY_1 && key <= KEY_0)
            return phone_entry(d, "1234567890"[key - KEY_1]);
        for (size_t digit = 0; digit < sizeof(keypad) / sizeof(keypad[0]); digit++)
            if (key == keypad[digit])
                return phone_entry(d, (char)('0' + digit));
        switch (key) {
        case KEY_BACKSPACE: case KEY_DELETE: return phone_entry(d, '\b');
        case KEY_EQUAL: case KEY_KPPLUS: return phone_entry(d, '+');
        case KEY_ENTER: case KEY_KPENTER:
            return modem_answer(&d->modem) || modem_dial(&d->modem, d->number);
        default: return false;
        }
    }
    if (d->page != FILES)
        return false;
    switch (key) {
    case KEY_UP: select_entry(d, -1, rows(s)); return true;
    case KEY_DOWN: select_entry(d, 1, rows(s)); return true;
    case KEY_ENTER: case KEY_KPENTER: visit_selected(d); return true;
    case KEY_BACKSPACE: visit_parent(d); return true;
    default: return false;
    }
}

static void click(struct desktop *d, const struct screen *s)
{
    int width = tab_width(s);
    if (d->y >= 84 && d->y < 122 && d->x >= MARGIN) {
        int offset = d->x - MARGIN, stride = width + 10;
        if (offset / stride < PAGE_COUNT && offset % stride < width)
            show_page(d, offset / stride);
        return;
    }
    if (d->page == PHONE) {
        const struct phone_layout layout = phone_layout(s);
        int x = d->x - MARGIN, y = d->y - layout.top;
        if (x >= 0 && y >= 0 && x / layout.column_width < PHONE_COLUMNS &&
            y / layout.row_height < PHONE_ROWS && x % layout.column_width < layout.column_width - 5 &&
            y % layout.row_height < layout.row_height - 3)
            press_phone_button(d, y / layout.row_height, x / layout.column_width);
        return;
    }
    if (d->page != FILES || d->x < MARGIN || d->x >= s->width - MARGIN)
        return;
    if (d->y >= 148 && d->y < 171 && d->x < MARGIN + 35) {
        visit_parent(d);
        return;
    }
    if (d->y >= 175 && d->y < 175 + rows(s) * ROW) {
        int index = d->first + (d->y - 175) / ROW;
        if (index < d->count) {
            d->selected = index;
            visit_selected(d);
        }
    }
}

static int absolute(int value, const struct input_absinfo *axis, int limit)
{
    if (axis->maximum <= axis->minimum)
        return clamp(value, 0, limit);
    int64_t offset = (int64_t)value - axis->minimum;
    int64_t span = (int64_t)axis->maximum - axis->minimum;
    return clamp((int)(offset * limit / span), 0, limit);
}

static bool event(struct desktop *d, const struct screen *s, struct pointer_axes *axes,
                  const struct input_event *e)
{
    if (e->type == EV_KEY && e->code == BTN_LEFT) {
        axes->left = e->value == 1;
        return false;
    }
    if (e->type == EV_SYN && e->code == SYN_REPORT && axes->left) {
        axes->left = false;
        click(d, s);
        return true;
    }
    if (e->type == EV_KEY && e->value == 1)
        return handle_key(d, s, e->code);
    if (e->type == EV_ABS && e->code == ABS_X)
        d->x = absolute(e->value, &axes->x, s->width - 1);
    else if (e->type == EV_ABS && e->code == ABS_Y)
        d->y = absolute(e->value, &axes->y, s->height - 1);
    else if (e->type == EV_REL && e->code == REL_X)
        d->x = clamp(d->x + e->value, 0, s->width - 1);
    else if (e->type == EV_REL && e->code == REL_Y)
        d->y = clamp(d->y + e->value, 0, s->height - 1);
    else
        return false;
    return true;
}

static void serve(const struct screen *s)
{
    struct desktop d = {.path = "/", .x = s->width / 2, .y = s->height / 2, .modem = {.fd = -1}};
    struct pointer_axes axes[INPUT_SLOTS] = {0};
    struct pollfd inputs[INPUT_SLOTS];
    for (int i = 0; i < INPUT_SLOTS; i++)
        inputs[i] = (struct pollfd){.fd = -1, .events = POLLIN};
    read_directory(&d);
    render(s, &d);

    while (!quit) {
        for (int i = 0; i < INPUT_SLOTS; i++) {
            if (inputs[i].fd >= 0)
                continue;
            char path[40];
            snprintf(path, sizeof(path), "/dev/input/event%d", i);
            int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
            if (fd >= 0) {
                inputs[i].fd = fd;
                axes[i] = (struct pointer_axes){0};
                ioctl(fd, EVIOCGABS(ABS_X), &axes[i].x);
                ioctl(fd, EVIOCGABS(ABS_Y), &axes[i].y);
            }
        }
        if (poll(inputs, INPUT_SLOTS, d.modem.started ? 100 : 1000) < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        bool changed = false;
        for (int i = 0; i < INPUT_SLOTS; i++) {
            if (inputs[i].revents & (POLLHUP | POLLERR | POLLNVAL)) {
                close(inputs[i].fd);
                inputs[i].fd = -1;
                continue;
            }
            if (!(inputs[i].revents & POLLIN))
                continue;
            struct input_event events[32];
            ssize_t size = read(inputs[i].fd, events, sizeof(events));
            if (size > 0)
                for (size_t j = 0; j < (size_t)size / sizeof(events[0]); j++)
                    changed |= event(&d, s, &axes[i], &events[j]);
        }
        if (modem_update(&d.modem) && d.page == PHONE)
            changed = true;
        if (changed)
            render(s, &d);
    }
    modem_close(&d.modem);
}

static bool valid_channel(struct fb_bitfield field, unsigned depth)
{
    return field.length > 0 && field.length <= 8 && field.offset < depth
        && field.length <= depth - field.offset && !field.msb_right;
}

int main(void)
{
    struct screen s;
    int framebuffer = open("/dev/fb0", O_RDWR | O_CLOEXEC);
    if (framebuffer < 0 || ioctl(framebuffer, FBIOGET_FSCREENINFO, &s.fix) ||
        ioctl(framebuffer, FBIOGET_VSCREENINFO, &s.var)) {
        perror("ocultum-shell: framebuffer");
        return 1;
    }
    unsigned depth = s.var.bits_per_pixel;
    if (s.fix.type != FB_TYPE_PACKED_PIXELS || s.fix.visual != FB_VISUAL_TRUECOLOR ||
        (depth != 16 && depth != 24 && depth != 32) || s.var.xres < 320 || s.var.yres < 240 ||
        s.var.xres > INT_MAX || s.var.yres > INT_MAX ||
        !valid_channel(s.var.red, depth) || !valid_channel(s.var.green, depth) ||
        !valid_channel(s.var.blue, depth)) {
        fputs("ocultum-shell: unsupported framebuffer format\n", stderr);
        return 1;
    }
    s.width = (int)s.var.xres;
    s.height = (int)s.var.yres;
    s.bytes = depth / 8;
    s.stride = s.fix.line_length;
    size_t start = (size_t)s.var.yoffset * s.stride + (size_t)s.var.xoffset * s.bytes;
    size_t end = start + (size_t)(s.height - 1) * s.stride + (size_t)s.width * s.bytes;
    if ((size_t)s.width * s.bytes > s.stride || end > s.fix.smem_len) {
        fputs("ocultum-shell: invalid framebuffer geometry\n", stderr);
        return 1;
    }
    unsigned char *mapping = mmap(NULL, s.fix.smem_len, PROT_READ | PROT_WRITE,
                                  MAP_SHARED, framebuffer, 0);
    if (mapping == MAP_FAILED) {
        perror("ocultum-shell: mmap");
        return 1;
    }
    s.pixels = mapping + start;
    signal(SIGTERM, stop);
    signal(SIGINT, stop);
    int terminal = open("/dev/tty2", O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (terminal >= 0) {
        ioctl(terminal, VT_ACTIVATE, 2);
        ioctl(terminal, KDSETMODE, KD_GRAPHICS);
    }
    fprintf(stderr, "ocultum-shell: ready on /dev/fb0 (%dx%d)\n", s.width, s.height);
    serve(&s);
    if (terminal >= 0) {
        ioctl(terminal, KDSETMODE, KD_TEXT);
        ioctl(terminal, VT_ACTIVATE, 1);
        close(terminal);
    }
    munmap(mapping, s.fix.smem_len);
    close(framebuffer);
    return 0;
}
