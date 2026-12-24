# A counter that the first request makes. It asks nobody, so its races last microseconds.
require "json"
require "socket"

class Counter
  attr_accessor :count

  def initialize
    @count = 0
    @lock = Mutex.new
  end

  def add
    @lock.synchronize do
      @count += 1
    end
  end
end

STARTING = Mutex.new
$counter = nil

def shared
  STARTING.synchronize do # Two first requests must not make two.
    $counter ||= Counter.new
  end
end

def answer(path)
  case path
  when "/add" then shared.add
  when "/open"
    $counter.count = 0 if $counter
    nil
  else $counter ? $counter.count : 0
  end
end

def serve(client)
  while (line = client.gets)
    size = 0
    while (header = client.gets.strip) != ""
      size = header[/\d+/].to_i if header.downcase.start_with?("content-length:")
    end
    client.read(size)
    body = JSON.generate(answer(line.split[1]))
    client.write("HTTP/1.1 200 OK\r\nContent-Length: #{body.bytesize}\r\n\r\n#{body}")
  end
  client.close
end

server = TCPServer.new("127.0.0.1", 0)
trap("TERM") { exit!(0) }
puts "http://127.0.0.1:#{server.addr[1]}"
$stdout.flush
loop { Thread.new(server.accept) { |client| serve(client) } }
