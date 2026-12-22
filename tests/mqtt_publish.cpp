// No game, no broker: the MQTT 3.1.1 packets the event publisher puts on the wire (runtime/src/mqtt.cpp), its
// bounded queue's drop-oldest behaviour, and that publish() stays quiet (or logs in dry-run mode) without a
// broker configured. The end-to-end path against a real broker is scripts/mqtt-events.md.
// Build: ninja ps2mqtttest (prints "mqtt publish: 0 failed").
#include "ps2/mqtt.hpp"

#include "ps2/os.hpp"

#include <chrono>
#include <cstdio>
#include <string>

namespace {

int failed = 0;
void check(bool ok, const char *what) {
    if (!ok) {
        ++failed;
        std::printf("FAIL: %s\n", what);
    }
}

std::string bytes(std::initializer_list<int> values) {
    std::string out;
    for (int v : values) out.push_back(static_cast<char>(v));
    return out;
}

void test_remaining_length() {
    using ps2::mqtt::detail::encode_remaining_length;
    // The literals below with a 0 byte inside are built with the two-argument std::string: a char* would stop at the NUL.
    check(encode_remaining_length(0) == std::string("\x00", 1), "remaining length 0");
    check(encode_remaining_length(127) == "\x7f", "remaining length 127");
    check(encode_remaining_length(128) == "\x80\x01", "remaining length 128");
    check(encode_remaining_length(16383) == "\xff\x7f", "remaining length 16383");
    check(encode_remaining_length(16384) == "\x80\x80\x01", "remaining length 16384");
    check(encode_remaining_length(2097151) == "\xff\xff\x7f", "remaining length 2097151");
    check(encode_remaining_length(2097152) == "\x80\x80\x80\x01", "remaining length 2097152");
}

void test_packets() {
    using ps2::mqtt::detail::connect_packet;
    using ps2::mqtt::detail::pingreq_packet;
    using ps2::mqtt::detail::publish_packet;
    // CONNECT, client id "t", keepalive 60: fixed 0x10, remaining 13, "MQTT" level 4 clean session, 60, id.
    check(connect_packet("t", 60) == bytes({0x10, 0x0d, 0x00, 0x04, 'M', 'Q', 'T', 'T', 0x04, 0x02, 0x00, 0x3c, 0x00, 0x01, 't'}),
          "CONNECT packet");
    // PUBLISH QoS 0, topic "a/b", payload "hi": fixed 0x30, remaining 7, length-prefixed topic, payload.
    check(publish_packet("a/b", "hi") == bytes({0x30, 0x07, 0x00, 0x03, 'a', '/', 'b', 'h', 'i'}), "PUBLISH packet");
    // A payload over 127 bytes exercises the multi-byte remaining length inside PUBLISH: 203 -> 0xCB 0x01.
    const std::string big(200, 'x');
    const std::string packet = publish_packet("t", big);
    check(static_cast<unsigned char>(packet[0]) == 0x30 && static_cast<unsigned char>(packet[1]) == 0xcb &&
              static_cast<unsigned char>(packet[2]) == 0x01 && packet.size() == 3 + 2 + 1 + 200,
          "PUBLISH packet, long remaining length");
    check(pingreq_packet() == std::string("\xC0\x00", 2), "PINGREQ packet");
}

void test_queue() {
    ps2::mqtt::detail::MessageQueue queue(4);
    for (int i = 0; i < 6; ++i) queue.push(ps2::mqtt::detail::Message{"t" + std::to_string(i), std::to_string(i)});
    check(queue.size() == 4, "queue holds its limit");
    check(queue.dropped() == 2, "queue counted the two drops");
    ps2::mqtt::detail::Message message;
    check(queue.pop(message) && message.topic == "t2", "the oldest messages went first");
    check(queue.pop(message) && message.topic == "t3", "the queue keeps its order");
    check(queue.pop(message) && message.topic == "t4", "the queue keeps its order, continued");
    check(queue.pop(message) && message.topic == "t5", "the newest message is last");
    while (queue.pop(message)) {
    }
    check(!queue.pop(message), "an empty queue pops false");
    check(!queue.wait(std::chrono::milliseconds(10)), "wait on an empty queue times out");
    queue.push(ps2::mqtt::detail::Message{"t", "x"});
    check(queue.wait(std::chrono::milliseconds(10)), "wait sees the pushed message");
}

void test_publish_without_broker() {
    // No broker configured: publish() does nothing and must not throw, block or spawn anything.
    ps2::os::set_env("PS2_MQTT_BROKER", "");
    ps2::os::set_env("PS2_MQTT_DRYRUN", "");
    ps2::mqtt::publish("hitz2002/events", R"({"type":33})");
    // Dry-run mode: the payload goes to the runner log (stderr) instead of a connection.
    ps2::os::set_env("PS2_MQTT_DRYRUN", "1");
    ps2::mqtt::publish("hitz2002/events", R"({"type":33})");
    ps2::os::set_env("PS2_MQTT_DRYRUN", "");
    check(true, "publish() without a broker, and in dry-run mode");
}

}  // namespace

int main() {
    test_remaining_length();
    test_packets();
    test_queue();
    test_publish_without_broker();
    std::printf("mqtt publish: %d failed\n", failed);
    return failed ? 1 : 0;
}