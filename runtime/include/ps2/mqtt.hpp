#pragma once

#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <mutex>
#include <string>
#include <utility>

// Publishing game events to an MQTT broker. Generic on purpose: the caller passes the topic and the payload,
// and nothing here knows any particular game. The game side of a port is injected into its translated units
// by that game's patch script (for NHL Hitz 2002: scripts/patch_hitz2002_events.py, documented in
// scripts/mqtt-events.md).
//
// Environment values, read by the runner's process:
//   PS2_MQTT_BROKER         host:port of the broker. Unset: publish() does nothing.
//   PS2_MQTT_TOPIC_PREFIX   prepended to every topic, default "ps2" (topic "<prefix>/<suffix>").
//   PS2_MQTT_DRYRUN         "1": write the payload to the runner log (stderr) instead of connecting.
//
// Fire-and-forget (QoS 0). publish() never blocks on the network: messages go into a bounded queue that a
// background thread drains. A full queue drops the oldest message (logged once); an unreachable broker is
// retried with backoff (logged once per failure episode), so the emulation thread only ever pays for the
// queue push. The worker thread is started on the first real publish and never joined: a running thread's
// destructor at exit would end the program (the pattern of runtime/src/gs/gpu/tiles.cpp).
namespace ps2::mqtt {

void publish(const char *topic_suffix, const std::string &payload);

namespace detail {

// The MQTT 3.1.1 wire format, exposed for tests/mqtt_publish.cpp.
std::string encode_remaining_length(std::size_t length);
std::string connect_packet(const std::string &client_id, std::uint16_t keepalive);
std::string publish_packet(const std::string &topic, const std::string &payload);  // QoS 0
std::string pingreq_packet();

struct Message {
    std::string topic;
    std::string payload;
};

// A bounded FIFO of messages. push() drops the oldest message when the queue is full and counts it.
class MessageQueue {
public:
    explicit MessageQueue(std::size_t limit) : limit_(limit) {}
    MessageQueue(const MessageQueue &) = delete;
    MessageQueue &operator=(const MessageQueue &) = delete;

    void push(Message message) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (items_.size() >= limit_) {
            items_.pop_front();
            ++dropped_;
        }
        items_.push_back(std::move(message));
    }

    void notify() {
        std::lock_guard<std::mutex> lock(mutex_);
        cv_.notify_one();
    }

    bool pop(Message &out) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (items_.empty()) return false;
        out = std::move(items_.front());
        items_.pop_front();
        return true;
    }

    // Waits until the queue holds something or the timeout passes; true when it holds something.
    bool wait(std::chrono::milliseconds timeout) {
        std::unique_lock<std::mutex> lock(mutex_);
        cv_.wait_for(lock, timeout, [this] { return !items_.empty(); });
        return !items_.empty();
    }

    std::size_t size() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return items_.size();
    }
    std::uint64_t dropped() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return dropped_;
    }
    std::size_t limit() const { return limit_; }

private:
    std::size_t limit_;
    mutable std::mutex mutex_;
    std::condition_variable cv_;
    std::deque<Message> items_;
    std::uint64_t dropped_ = 0;
};

}  // namespace detail
}  // namespace ps2::mqtt