#include <FL/Fl.H>
#include <FL/Fl_Box.H>
#include <FL/Fl_Button.H>
#include <FL/Fl_Choice.H>
#include <FL/Fl_Group.H>
#include <FL/Fl_Input.H>
#include <FL/Fl_Secret_Input.H>
#include <FL/Fl_Tabs.H>
#include <FL/Fl_Value_Slider.H>
#include <FL/Fl_Window.H>
#include <FL/x.H>

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <cstdlib>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <functional>
#include <future>
#include <sstream>
#include <string>
#include <vector>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

struct Result {
    std::string message;
    std::vector<std::string> entries;
};

struct CommandResult {
    bool ok = false;
    std::string output;
};

CommandResult command(std::vector<std::string> args) {
    args.insert(args.begin(), {"timeout", "12"});
    std::vector<char *> argv;
    for (auto &arg : args) argv.push_back(arg.data());
    argv.push_back(nullptr);

    int output[2];
    if (pipe(output) < 0) return {};
    const pid_t child = fork();
    if (child == 0) {
        close(output[0]);
        dup2(output[1], STDOUT_FILENO);
        dup2(output[1], STDERR_FILENO);
        close(output[1]);
        const int input = open("/dev/null", O_RDONLY);
        if (input >= 0) {
            dup2(input, STDIN_FILENO);
            if (input != STDIN_FILENO) close(input);
        }
        execvp(argv[0], argv.data());
        _exit(127);
    }
    close(output[1]);
    CommandResult result;
    char buffer[1024];
    ssize_t bytes;
    while ((bytes = read(output[0], buffer, sizeof(buffer))) > 0) {
        if (result.output.size() < 32768) result.output.append(buffer, bytes);
    }
    close(output[0]);
    if (child > 0) {
        int status = -1;
        while (waitpid(child, &status, 0) < 0 && errno == EINTR) {}
        result.ok = WIFEXITED(status) && WEXITSTATUS(status) == 0;
    }
    return result;
}

std::string first_line(const std::string &text) {
    return text.substr(0, text.find('\n'));
}

std::string wpa_socket() {
    namespace fs = std::filesystem;
    std::error_code error;
    for (fs::directory_iterator it("/run/wpa_supplicant", error), end;
         !error && it != end; it.increment(error)) {
        if (it->is_socket(error)) return it->path().string();
    }
    return {};
}

// Send commands directly to wpa_supplicant, keeping credentials out of argv.
std::string wpa(const std::string &remote, const std::string &request) {
    sockaddr_un peer{};
    sockaddr_un local{};
    char dir[] = "/run/tinydesk/wpa.XXXXXX";
    if (!mkdtemp(dir)) return {};
    std::string endpoint = std::string(dir) + "/socket";
    const int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    std::string result;
    if (fd >= 0 && remote.size() < sizeof(peer.sun_path)) {
        peer.sun_family = local.sun_family = AF_UNIX;
        std::memcpy(local.sun_path, endpoint.c_str(), endpoint.size() + 1);
        std::memcpy(peer.sun_path, remote.c_str(), remote.size() + 1);
        const timeval timeout{2, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        if (bind(fd, reinterpret_cast<sockaddr *>(&local), sizeof(local)) == 0 &&
            connect(fd, reinterpret_cast<sockaddr *>(&peer), sizeof(peer)) == 0 &&
            send(fd, request.data(), request.size(), 0) >= 0) {
            char buffer[16384];
            const auto size = recv(fd, buffer, sizeof(buffer), 0);
            if (size > 0) result.assign(buffer, size);
        }
    }
    if (fd >= 0) close(fd);
    unlink(endpoint.c_str());
    rmdir(dir);
    return result;
}

std::string hex_bytes(const std::string &value) {
    const char digits[] = "0123456789abcdef";
    std::string hex;
    for (const unsigned char byte : value) {
        hex += digits[byte >> 4];
        hex += digits[byte & 15];
    }
    return hex;
}

Result wifi_scan() {
    const auto socket = wpa_socket();
    if (socket.empty()) return {"No Wi-Fi adapter detected.", {}};
    const auto response = wpa(socket, "SCAN");
    if (response.empty() || response == "FAIL\n") return {"Wi-Fi scan failed.", {}};
    sleep(3);
    std::istringstream rows(wpa(socket, "SCAN_RESULTS"));
    std::string row;
    std::getline(rows, row);
    Result result;
    while (std::getline(rows, row)) {
        const auto tab = row.rfind('\t');
        if (tab == std::string::npos || tab + 1 == row.size()) continue;
        const auto ssid = row.substr(tab + 1);
        // Escaped byte sequences cannot be copied faithfully into a text field.
        if (ssid.find('\\') != std::string::npos) continue;
        if (std::find(result.entries.begin(), result.entries.end(), ssid) == result.entries.end())
            result.entries.push_back(ssid);
    }
    result.message = result.entries.empty() ? "No networks found." : "Choose a network or enter its name.";
    return result;
}

Result wifi_connect(const std::string &ssid, const std::string &pass, const std::string &security) {
    const auto socket = wpa_socket();
    if (socket.empty()) return {"No Wi-Fi adapter detected.", {}};
    if (ssid.empty() || ssid.size() > 32) return {"Enter a Wi-Fi name of 1–32 bytes.", {}};
    if (security != "NONE" && (pass.size() < 8 || pass.size() > 63 ||
        !std::all_of(pass.begin(), pass.end(), [](unsigned char c) { return c >= 32 && c <= 126; })))
        return {"Enter a password of 8–63 printable ASCII characters.", {}};

    const auto id = first_line(wpa(socket, "ADD_NETWORK"));
    if (id.empty() || id.find_first_not_of("0123456789") != std::string::npos)
        return {"Could not create a Wi-Fi profile.", {}};
    const auto set = [&](const std::string &field) {
        return wpa(socket, "SET_NETWORK " + id + " " + field) == "OK\n";
    };
    std::string escaped;
    for (const auto c : pass) {
        if (c == '\\' || c == '"') escaped += '\\';
        escaped += c;
    }
    const bool configured = set("ssid " + hex_bytes(ssid)) && set("scan_ssid 1") &&
        set("key_mgmt " + security) &&
        (security == "NONE" || (security == "SAE"
            ? set("sae_password \"" + escaped + "\"") && set("ieee80211w 2")
            : set("psk \"" + escaped + "\"")));
    if (!configured || wpa(socket, "SELECT_NETWORK " + id) != "OK\n") {
        wpa(socket, "REMOVE_NETWORK " + id);
        return {"Could not apply Wi-Fi settings.", {}};
    }
    for (int attempt = 0; attempt < 12; ++attempt) {
        sleep(1);
        const auto status = wpa(socket, "STATUS");
        if (status.find("\nid=" + id + "\n") != std::string::npos &&
            status.find("wpa_state=COMPLETED\n") != std::string::npos) {
            if (wpa(socket, "SAVE_CONFIG") != "OK\n")
                return {"Connected. The Wi-Fi profile could not be saved.", {}};
            const int state = open("/var/lib/tinydesk", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
            const bool saved = state >= 0 && syncfs(state) == 0;
            if (state >= 0) close(state);
            return {saved ? "Connected. The Wi-Fi profile was saved."
                          : "Connected. The Wi-Fi profile could not be written to disk.", {}};
        }
    }
    wpa(socket, "REMOVE_NETWORK " + id);
    return {"Could not associate. Check the password, security mode and signal.", {}};
}

Result audio(const std::string &value) {
    const auto mixers = command({"amixer", "scontrols"});
    if (!mixers.ok || mixers.output.empty()) return {"No ALSA mixer detected.", {}};
    std::string control;
    for (const char *name : {"Master", "Headphone", "PCM", "Speaker", "Digital"}) {
        if (mixers.output.find(std::string("'") + name + "',0") != std::string::npos) {
            control = name;
            break;
        }
    }
    if (control.empty()) return {"No supported playback control. Check the ALSA card.", {}};
    const auto result = value.empty() ? command({"amixer", "sget", control})
                                      : command({"amixer", "sset", control, value});
    if (!result.ok) return {"ALSA could not apply the requested setting.", {}};
    const auto percent = result.output.find("%]");
    const auto open = percent == std::string::npos ? percent : result.output.rfind('[', percent);
    const auto volume = open == std::string::npos ? std::string() :
        result.output.substr(open + 1, percent - open - 1);
    const auto muted = result.output.find("[off]") != std::string::npos;
    return {control + (volume.empty() ? "" : "  " + volume + "%") + (muted ? "  Muted" : ""),
            volume.empty() ? std::vector<std::string>{} : std::vector<std::string>{volume}};
}

bool bluetooth_address(const std::string &address) {
    if (address.size() != 17) return false;
    for (size_t i = 0; i < address.size(); ++i)
        if (i % 3 == 2 ? address[i] != ':' : !std::isxdigit(static_cast<unsigned char>(address[i])))
            return false;
    return true;
}

Result bluetooth(const std::string &action, const std::string &address) {
    const auto adapter = command({"bluetoothctl", "--timeout", "3", "show"});
    if (!adapter.ok || adapter.output.find("Controller ") == std::string::npos)
        return {"No Bluetooth controller detected.", {}};
    if (action == "scan") {
        command({"bluetoothctl", "--timeout", "5", "scan", "on"});
        const auto devices = command({"bluetoothctl", "--timeout", "3", "devices"});
        std::istringstream rows(devices.output);
        std::string row;
        Result result;
        while (std::getline(rows, row))
            if (row.compare(0, 7, "Device ") == 0 && bluetooth_address(row.substr(7, 17)))
                result.entries.push_back(row.substr(7));
        result.message = result.entries.empty() ? "No devices found. Check Bluetooth power and discovery."
                                               : "Select a Bluetooth device.";
        return result;
    }
    if (action == "on" || action == "off") {
        const auto result = command({"bluetoothctl", "--timeout", "5", "power", action});
        return {result.ok ? "Bluetooth power " + action + "." : first_line(result.output), {}};
    }
    if (!bluetooth_address(address)) return {"Select a device or enter its Bluetooth address.", {}};
    const auto result = command({"bluetoothctl", "--agent", "NoInputNoOutput",
                                 "--timeout", "10", action, address});
    const auto failed = result.output.find("Failed");
    return {result.ok && failed == std::string::npos ? "Bluetooth " + action + " completed."
        : failed == std::string::npos ? "Bluetooth operation failed." : first_line(result.output.substr(failed)), {}};
}

template <typename Group>
struct ClosedGroup : Group {
    template <typename... Args>
    explicit ClosedGroup(Args... args) : Group(args...) { this->end(); }
};

class Settings {
    ClosedGroup<Fl_Window> window{590, 315, "TinyDesk Settings"};
    ClosedGroup<Fl_Tabs> tabs{12, 12, 566, 247};
    ClosedGroup<Fl_Group> wifi{12, 40, 566, 219, "Wi-Fi"};
    Fl_Choice networks{153, 52, 286, 28, "Networks"};
    Fl_Button scan_wifi{453, 52, 110, 28, "Scan"};
    Fl_Input ssid{153, 91, 410, 28, "Network name"};
    Fl_Choice security{153, 130, 410, 28, "Security"};
    Fl_Secret_Input password{153, 169, 410, 28, "Password"};
    Fl_Button join{453, 210, 110, 28, "Connect"};
    ClosedGroup<Fl_Group> sound{12, 40, 566, 219, "Sound"};
    Fl_Value_Slider volume{153, 67, 410, 30, "Volume"};
    Fl_Button refresh_sound{153, 112, 124, 30, "Read volume"};
    Fl_Button mute{287, 112, 124, 30, "Toggle mute"};
    Fl_Button apply_volume{421, 112, 142, 30, "Set volume"};
    ClosedGroup<Fl_Group> bt{12, 40, 566, 219, "Bluetooth"};
    Fl_Button bt_on{153, 52, 90, 28, "Power on"};
    Fl_Button bt_off{253, 52, 90, 28, "Power off"};
    Fl_Button bt_scan{453, 52, 110, 28, "Scan"};
    Fl_Choice devices{153, 91, 410, 28, "Devices"};
    Fl_Input address{153, 130, 410, 28, "Device address"};
    Fl_Button pair{153, 177, 124, 28, "Pair"};
    Fl_Button connect{287, 177, 124, 28, "Connect"};
    Fl_Button disconnect{421, 177, 142, 28, "Disconnect"};
    Fl_Box status{20, 265, 550, 40};
    std::future<Result> pending;
    std::function<void(const Result &)> update;
    std::vector<std::string> ssids;
    std::vector<std::string> addresses;
    const Atom instance_selection;
    const Window instance_window;

    static int activate(void *event, void *state) {
        const auto &message = static_cast<XEvent *>(event)->xclient;
        auto &self = *static_cast<Settings *>(state);
        if (message.type != ClientMessage || message.message_type != self.instance_selection ||
            message.window != self.instance_window || message.format != 32) return 0;

        XEvent request{};
        request.xclient.type = ClientMessage;
        request.xclient.window = fl_xid(&self.window);
        request.xclient.message_type = XInternAtom(fl_display, "_NET_ACTIVE_WINDOW", False);
        request.xclient.format = 32;
        // A panel activation asks Openbox to restore, raise and focus the window.
        request.xclient.data.l[0] = 2;
        XSendEvent(fl_display, DefaultRootWindow(fl_display), False,
                   SubstructureRedirectMask | SubstructureNotifyMask, &request);
        XFlush(fl_display);
        return 1;
    }

    template <typename Callback>
    void bind(Fl_Widget &widget, Callback) {
        widget.callback([](Fl_Widget *, void *self) { Callback{}(*static_cast<Settings *>(self)); }, this);
    }

    static void poll(void *state) {
        auto &self = *static_cast<Settings *>(state);
        if (self.pending.wait_for(std::chrono::seconds(0)) != std::future_status::ready) {
            Fl::repeat_timeout(.1, poll, state);
            return;
        }
        const auto result = self.pending.get();
        self.tabs.activate();
        self.status.copy_label(result.message.c_str());
        if (self.update) self.update(result);
    }

    void start(std::function<Result()> work, std::function<void(const Result &)> done = {}) {
        if (pending.valid()) return;
        update = std::move(done);
        tabs.deactivate();
        status.copy_label("Working…");
        pending = std::async(std::launch::async, [work = std::move(work)] {
            try { return work(); }
            catch (...) { return Result{"The operation could not be completed.", {}}; }
        });
        Fl::add_timeout(.1, poll, this);
    }

    void audio_job(std::string value) {
        start([value] { return audio(value); }, [this](const auto &result) {
            if (!result.entries.empty()) volume.value(std::atoi(result.entries[0].c_str()));
        });
    }

    void bluetooth_job(const std::string &action) {
        const std::string target = address.value();
        start([action, target] { return bluetooth(action, target); }, [this, action](const auto &result) {
            if (action != "scan") return;
            addresses = result.entries;
            choices(devices, addresses);
        });
    }

    static void choices(Fl_Choice &choice, const std::vector<std::string> &items) {
        choice.clear();
        for (const auto &item : items) {
            std::string label;
            for (const auto c : item) {
                if (std::strchr("/&|_\\", c)) label += '\\';
                label += c;
            }
            choice.add(label.c_str());
        }
        choice.value(-1);
    }

public:
    Settings(Atom selection, Window instance)
        : instance_selection(selection), instance_window(instance) {
        // FLTK groups constructed as members need explicit parent assignment.
        window.add(tabs);
        window.add(status);
        window.resizable(tabs);
        window.size_range(window.w(), window.h());
        tabs.add(wifi);
        tabs.add(sound);
        tabs.add(bt);
        for (auto *w : std::vector<Fl_Widget *>{&networks, &scan_wifi, &ssid, &security, &password, &join})
            wifi.add(*w);
        for (auto *w : std::vector<Fl_Widget *>{&volume, &refresh_sound, &mute, &apply_volume})
            sound.add(*w);
        for (auto *w : std::vector<Fl_Widget *>{&bt_on, &bt_off, &bt_scan, &devices, &address,
                                                &pair, &connect, &disconnect})
            bt.add(*w);
        tabs.value(&wifi);
        status.align(FL_ALIGN_LEFT | FL_ALIGN_INSIDE | FL_ALIGN_WRAP);
        security.add("WPA2 Personal|WPA3 Personal|Open network");
        security.value(0);
        volume.type(FL_HOR_NICE_SLIDER);
        volume.bounds(0, 100);
        volume.step(1);
        bind(networks, [](Settings &s) {
            const auto item = s.networks.value();
            if (item >= 0 && size_t(item) < s.ssids.size()) s.ssid.value(s.ssids[item].c_str());
        });
        bind(scan_wifi, [](Settings &s) {
            s.start(wifi_scan, [&s](const auto &result) {
                s.ssids = result.entries;
                choices(s.networks, s.ssids);
            });
        });
        bind(join, [](Settings &s) {
            const std::string ssid = s.ssid.value(), pass = s.password.value();
            const std::string mode = s.security.value() == 2 ? "NONE" :
                                     s.security.value() == 1 ? "SAE" : "WPA-PSK";
            s.password.value("");
            s.start([ssid, pass, mode] { return wifi_connect(ssid, pass, mode); });
        });
        bind(refresh_sound, [](Settings &s) { s.audio_job(""); });
        bind(mute, [](Settings &s) { s.audio_job("toggle"); });
        bind(apply_volume, [](Settings &s) { s.audio_job(std::to_string(int(s.volume.value())) + "%"); });
        bind(bt_on, [](Settings &s) { s.bluetooth_job("on"); });
        bind(bt_off, [](Settings &s) { s.bluetooth_job("off"); });
        bind(bt_scan, [](Settings &s) { s.bluetooth_job("scan"); });
        bind(pair, [](Settings &s) { s.bluetooth_job("pair"); });
        bind(connect, [](Settings &s) { s.bluetooth_job("connect"); });
        bind(disconnect, [](Settings &s) { s.bluetooth_job("disconnect"); });
        bind(devices, [](Settings &s) {
            const auto item = s.devices.value();
            if (item >= 0 && size_t(item) < s.addresses.size())
                s.address.value(s.addresses[item].substr(0, 17).c_str());
        });
    }

    int run(int argc, char **argv) {
        window.show(argc, argv);
        Fl::add_system_handler(activate, this);
        const int result = Fl::run();
        Fl::remove_system_handler(activate);
        return result;
    }
};

int main(int argc, char **argv) {
    Fl::args(argc, argv);
    fl_open_display();
    const Window root = DefaultRootWindow(fl_display);
    const auto selection_name = "_TINYDESK_SETTINGS_INSTANCE_S" +
        std::to_string(DefaultScreen(fl_display));
    const Atom selection = XInternAtom(fl_display, selection_name.c_str(), False);

    // Serialize ownership so simultaneous launches agree on a single instance.
    XGrabServer(fl_display);
    const Window owner = XGetSelectionOwner(fl_display, selection);
    if (owner != None) {
        XEvent request{};
        request.xclient.type = ClientMessage;
        request.xclient.window = owner;
        request.xclient.message_type = selection;
        request.xclient.format = 32;
        XSendEvent(fl_display, owner, False, NoEventMask, &request);
        XUngrabServer(fl_display);
        XFlush(fl_display);
        return 0;
    }

    const Window instance = XCreateSimpleWindow(fl_display, root, 0, 0, 1, 1, 0, 0, 0);
    XSetSelectionOwner(fl_display, selection, instance, CurrentTime);
    XUngrabServer(fl_display);
    XFlush(fl_display);

    Fl::scheme("gtk+");
    Settings settings(selection, instance);
    const int result = settings.run(argc, argv);
    XDestroyWindow(fl_display, instance);
    return result;
}
