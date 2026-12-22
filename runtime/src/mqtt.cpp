// The MQTT side of ps2::mqtt (runtime/include/ps2/mqtt.hpp): a minimal MQTT 3.1.1 client, QoS 0.
//
// The emulation thread calls publish() and only ever pays for a queue push; one background thread owns the
// socket, connects, handshakes, sends PUBLISHes, keeps the connection alive with PINGREQ and reconnects with
// backoff when the broker goes away. Nothing here blocks the game: a broker that is down or slow costs queue
// space and log lines, never frames.
//
// Windows: Winsock (ws2_32). The browser build (Emscripten) has no raw TCP: publish() logs in dry-run mode
// and otherwise does nothing.
#include "ps2/mqtt.hpp"

#include "ps2/os.hpp"

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <mutex>
#include <thread>

#if defined(_WIN32)
#include <process.h>
#include <winsock2.h>
#include <ws2tcpip.h>
using mqtt_socket = SOCKET;
constexpr mqtt_socket kBadSocket = INVALID_SOCKET;
using mqtt_pollfd = WSAPOLLFD;
inline int mqtt_poll(mqtt_pollfd *fds, unsigned int count, int ms) { return WSAPoll(fds, count, ms); }
inline void mqtt_close(mqtt_socket s) { closesocket(s); }
inline void set_nonblocking(mqtt_socket s, bool on) {
    u_mode mode = on ? 1u : 0u;
    ioctlsocket(s, FIONBIO, &mode);
}
inline std::string socket_error() { return "winsock error " + std::to_string(WSAGetLastError()); }
constexpr int kWouldBlock = WSAEWOULDBLOCK;
#elif !defined(__EMSCRIPTEN__)
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>
using mqtt_socket = int;
constexpr mqtt_socket kBadSocket = -1;
using mqtt_pollfd = pollfd;
inline int mqtt_poll(mqtt_pollfd *fds, unsigned int count, int ms) { return ::poll(fds, count, ms); }
inline void mqtt_close(mqtt_socket s) { ::close(s); }
inline void set_nonblocking(mqtt_socket s, bool on) {
    int flags = fcntl(s, F_GETFL, 0);
    if (flags >= 0) fcntl(s, F_SETFL, on ? (flags | O_NONBLOCK) : (flags & ~O_NONBLOCK));
}
inline std::string socket_error() { return std::string(std::strerror(errno)); }
constexpr int kWouldBlock = EAGAIN;
#endif

namespace ps2::mqtt::detail {

std::string encode_remaining_length(std::size_t length) {
    std::string out;
    do {
        auto byte = static_cast<unsigned char>(length % 128u);
        length /= 128u;
        if (length != 0) byte |= 0x80u;
        out.push_back(static_cast<char>(byte));
    } while (length != 0);
    return out;
}

static void append_u16(std::string &out, std::uint16_t value) {
    out.push_back(static_cast<char>((value >> 8) & 0xFF));
    out.push_back(static_cast<char>(value & 0xFF));
}

std::string connect_packet(const std::string &client_id, std::uint16_t keepalive) {
    std::string rest;
    rest.push_back('\0');  // the protocol name "MQTT", length prefixed
    rest.push_back('\4');
    rest += "MQTT";
    rest.push_back('\4');     // the protocol level: 4 is 3.1.1
    rest.push_back('\x02');   // the flags: a clean session
    append_u16(rest, keepalive);
    append_u16(rest, static_cast<std::uint16_t>(client_id.size()));
    rest += client_id;
    std::string out;
    out.push_back('\x10');  // CONNECT
    out += encode_remaining_length(rest.size());
    out += rest;
    return out;
}

std::string publish_packet(const std::string &topic, const std::string &payload) {
    std::string rest;
    append_u16(rest, static_cast<std::uint16_t>(topic.size()));
    rest += topic;
    rest += payload;
    std::string out;
    out.push_back('\x30');  // PUBLISH, QoS 0: no packet identifier follows the topic
    out += encode_remaining_length(rest.size());
    out += rest;
    return out;
}

std::string pingreq_packet() { return std::string("\xC0\x00", 2); }

}  // namespace ps2::mqtt::detail

#if !defined(__EMSCRIPTEN__)

namespace {

constexpr std::size_t kQueueLimit = 256;
constexpr int kKeepaliveSeconds = 60;
constexpr int kPingIdleSeconds = 45;
constexpr int kConnectTimeoutMs = 3000;
constexpr int kSendTimeoutMs = 2000;
constexpr int kReplyTimeoutMs = 3000;

ps2::mqtt::detail::MessageQueue g_queue(kQueueLimit);
std::thread *g_worker = nullptr;  // never joined or destroyed (see ps2/mqtt.hpp)
std::once_flag g_worker_once;
bool g_drop_logged = false;  // only the emulation thread pushes, so only it reads and writes this

std::string client_id() {
#if defined(_WIN32)
    return "ps2run-" + std::to_string(static_cast<unsigned long>(_getpid()));
#else
    return "ps2run-" + std::to_string(static_cast<unsigned long>(getpid()));
#endif
}

// Splits "host:port" at the last colon; an IPv6 literal may wrap the host in brackets.
bool split_host_port(const std::string &broker, std::string &host, std::string &port) {
    const std::string::size_type colon = broker.rfind(':');
    if (colon == std::string::npos || colon == 0 || colon + 1 == broker.size()) return false;
    host = broker.substr(0, colon);
    port = broker.substr(colon + 1);
    if (host.size() >= 2 && host.front() == '[' && host.back() == ']') host = host.substr(1, host.size() - 2);
    return true;
}

// Writes everything, waiting for writability within the deadline; false on a socket error or timeout.
bool send_all(mqtt_socket s, const std::string &data) {
    std::size_t sent = 0;
    while (sent < data.size()) {
        const auto *begin = reinterpret_cast<const char *>(data.data()) + sent;
        const auto n = ::send(s, begin, static_cast<int>(data.size() - sent), 0);
        if (n > 0) {
            sent += static_cast<std::size_t>(n);
            continue;
        }
#if defined(_WIN32)
        if (WSAGetLastError() != kWouldBlock) return false;
#else
        if (errno != kWouldBlock && errno != EINTR) return false;
#endif
        mqtt_pollfd pfd{s, POLLOUT, 0};
        if (mqtt_poll(&pfd, 1, kSendTimeoutMs) <= 0 || (pfd.revents & (POLLERR | POLLHUP)) != 0) return false;
    }
    return true;
}

// Reads exactly n bytes within the deadline; false on a socket error, a hangup or the timeout.
bool recv_exact(mqtt_socket s, char *buffer, std::size_t n, int timeout_ms) {
    std::size_t got = 0;
    while (got < n) {
        mqtt_pollfd pfd{s, POLLIN, 0};
        if (mqtt_poll(&pfd, 1, timeout_ms) <= 0 || (pfd.revents & (POLLERR | POLLHUP)) != 0) return false;
        const auto n_read = ::recv(s, buffer + static_cast<int>(got), static_cast<int>(n - got), 0);
        if (n_read > 0) {
            got += static_cast<std::size_t>(n_read);
            continue;
        }
#if defined(_WIN32)
        if (WSAGetLastError() == kWouldBlock) continue;
        return false;
#else
        if (errno == kWouldBlock || errno == EINTR) continue;
        return false;
#endif
    }
    return true;
}

// Waits for one control packet whose fixed header matches `fixed` in its type nibble (CONNACK 0x20, PINGRESP
// 0xD0) and checks it; the CONNACK return code must be 0.
bool expect_reply(mqtt_socket s, unsigned char fixed, int timeout_ms, std::string &error) {
    char header[2];
    if (!recv_exact(s, header, 2, timeout_ms)) {
        error = "no reply from the broker";
        return false;
    }
    if ((static_cast<unsigned char>(header[0]) & 0xF0) != (fixed & 0xF0)) {
        error = "the broker answered with packet type " + std::to_string((static_cast<unsigned char>(header[0]) & 0xF0) >> 4);
        return false;
    }
    std::size_t length = 0;
    for (int shift = 0; ; shift += 7) {
        char byte;
        if (!recv_exact(s, &byte, 1, timeout_ms)) {
            error = "a truncated packet from the broker";
            return false;
        }
        length |= static_cast<std::size_t>(static_cast<unsigned char>(byte) & 0x7F) << shift;
        if ((static_cast<unsigned char>(byte) & 0x80) == 0) break;
    }
    if (length == 0) return true;
    std::string body(length, '\0');
    if (!recv_exact(s, body.data(), length, timeout_ms)) {
        error = "a truncated packet from the broker";
        return false;
    }
    if ((fixed & 0xF0) == 0x20 && length >= 2 && static_cast<unsigned char>(body[1]) != 0) {
        error = "the broker refused the connection (code " + std::to_string(static_cast<int>(static_cast<unsigned char>(body[1]))) + ")";
        return false;
    }
    return true;
}

mqtt_socket connect_broker(const std::string &host, const std::string &port, std::string &error) {
    addrinfo hints{};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    addrinfo *results = nullptr;
    const int gai = getaddrinfo(host.c_str(), port.c_str(), &hints, &results);
    if (gai != 0 || results == nullptr) {
        error = "cannot resolve " + host + ":" + port;
        if (results != nullptr) freeaddrinfo(results);
        return kBadSocket;
    }
    mqtt_socket s = kBadSocket;
    for (addrinfo *ai = results; ai != nullptr; ai = ai->ai_next) {
        s = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (s == kBadSocket) continue;
        set_nonblocking(s, true);
        const int r = ::connect(s, ai->ai_addr, static_cast<int>(ai->ai_addrlen));
        if (r != 0) {
#if defined(_WIN32)
            if (WSAGetLastError() != WSAEINPROGRESS) {
#else
            if (errno != EINPROGRESS) {
#endif
                mqtt_close(s);
                s = kBadSocket;
                continue;
            }
            mqtt_pollfd pfd{s, POLLOUT, 0};
            if (mqtt_poll(&pfd, 1, kConnectTimeoutMs) <= 0 || (pfd.revents & POLLERR) != 0) {
                mqtt_close(s);
                s = kBadSocket;
                continue;
            }
        }
        int socket_error_value = 0;
        auto len = static_cast<socklen_t>(sizeof socket_error_value);
        if (getsockopt(s, SOL_SOCKET, SO_ERROR, reinterpret_cast<char *>(&socket_error_value), &len) != 0 || socket_error_value != 0) {
            mqtt_close(s);
            s = kBadSocket;
            continue;
        }
        break;
    }
    freeaddrinfo(results);
    if (s == kBadSocket) {
        error = "cannot connect";
        return kBadSocket;
    }
    const int on = 1;
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char *>(&on), sizeof on);
    error.clear();
    return s;
}

void worker_main(std::string broker) {
#if defined(_WIN32)
    WSADATA wsa_data;
    WSAStartup(MAKEWORD(2, 2), &wsa_data);
#endif
    std::string host, port;
    if (!split_host_port(broker, host, port)) {
        std::fprintf(stderr, "[mqtt] PS2_MQTT_BROKER '%s' is not host:port; not publishing\n", broker.c_str());
        return;
    }
    const std::string id = client_id();
    int backoff_ms = 1000;
    int failures = 0;
    bool connected = false;
    mqtt_socket sock = kBadSocket;
    auto last_send = std::chrono::steady_clock::now();
    for (;;) {
        if (!connected) {
            std::string error;
            sock = connect_broker(host, port, error);
            if (sock == kBadSocket) {
                if (failures == 0 || failures % 30 == 0)
                    std::fprintf(stderr, "[mqtt] %s; retrying every %d s\n", error.c_str(), backoff_ms / 1000);
                ++failures;
                std::this_thread::sleep_for(std::chrono::milliseconds(backoff_ms));
                if (backoff_ms < 30000) backoff_ms *= 2;
                continue;
            }
            std::fprintf(stderr, "[mqtt] connected to %s%s\n", broker.c_str(), failures > 0 ? " (after retries)" : "");
            connected = true;
            failures = 0;
            backoff_ms = 1000;
            if (!send_all(sock, ps2::mqtt::detail::connect_packet(id, kKeepaliveSeconds)) ||
                !expect_reply(sock, 0x20, kReplyTimeoutMs, error)) {
                std::fprintf(stderr, "[mqtt] the handshake failed (%s); reconnecting\n", error.empty() ? socket_error().c_str() : error.c_str());
                mqtt_close(sock);
                sock = kBadSocket;
                connected = false;
                continue;
            }
            last_send = std::chrono::steady_clock::now();
        }
        ps2::mqtt::detail::Message message;
        if (g_queue.pop(message)) {
            if (!send_all(sock, ps2::mqtt::detail::publish_packet(message.topic, message.payload))) {
                std::fprintf(stderr, "[mqtt] the send failed (%s); reconnecting\n", socket_error().c_str());
                mqtt_close(sock);
                sock = kBadSocket;
                connected = false;
            } else {
                last_send = std::chrono::steady_clock::now();
            }
            continue;
        }
        const auto idle = std::chrono::duration_cast<std::chrono::seconds>(std::chrono::steady_clock::now() - last_send).count();
        if (idle >= kPingIdleSeconds) {
            std::string error;
            if (!send_all(sock, ps2::mqtt::detail::pingreq_packet()) || !expect_reply(sock, 0xD0, kReplyTimeoutMs, error)) {
                std::fprintf(stderr, "[mqtt] the keepalive failed (%s); reconnecting\n", error.empty() ? socket_error().c_str() : error.c_str());
                mqtt_close(sock);
                sock = kBadSocket;
                connected = false;
                continue;
            }
            last_send = std::chrono::steady_clock::now();
        }
        g_queue.wait(std::chrono::milliseconds(5000));
    }
}

}  // namespace

#endif  // !defined(__EMSCRIPTEN__)

namespace ps2::mqtt {

void publish(const char *topic_suffix, const std::string &payload) {
    const std::string broker = os::env("PS2_MQTT_BROKER");
    const bool dryrun = os::env("PS2_MQTT_DRYRUN") == "1";
    std::string prefix = os::env("PS2_MQTT_TOPIC_PREFIX");
    if (prefix.empty()) prefix = "ps2";
    const std::string topic = prefix + "/" + topic_suffix;
    if (dryrun) {
        std::fprintf(stderr, "[mqtt-dryrun] %s %s\n", topic.c_str(), payload.c_str());
        return;
    }
#if defined(__EMSCRIPTEN__)
    (void)broker;
    return;  // the browser build has no raw TCP; PS2_MQTT_DRYRUN=1 gives the payloads in the log
#else
    if (broker.empty()) return;
    std::call_once(g_worker_once, [broker] { g_worker = new std::thread(worker_main, broker); });
    const std::uint64_t dropped_before = g_queue.dropped();
    g_queue.push(detail::Message{topic, payload});
    if (g_queue.dropped() != dropped_before && !g_drop_logged) {
        g_drop_logged = true;
        std::fprintf(stderr, "[mqtt] the queue is full (%zu messages): dropping the oldest ones\n", kQueueLimit);
    }
    g_queue.notify();
#endif
}

}  // namespace ps2::mqtt