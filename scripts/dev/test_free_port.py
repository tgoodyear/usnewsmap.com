import importlib.util
import socket
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("free_port", Path(__file__).with_name("free_port.py"))
free_port = importlib.util.module_from_spec(spec)
spec.loader.exec_module(free_port)


def held(kind):
    s = socket.socket(socket.AF_INET, kind)
    s.bind((free_port.HOST, 0))
    return s


class PickTest(unittest.TestCase):
    def test_the_port_it_prints_can_be_bound_for_all_three_sockets(self):
        port = free_port.pick()
        for kind, number in ((socket.SOCK_STREAM, port), (socket.SOCK_STREAM, port + 1), (socket.SOCK_DGRAM, port)):
            with socket.socket(socket.AF_INET, kind) as s:
                s.bind((free_port.HOST, number))

    def test_skips_a_port_whose_grpc_neighbour_is_taken(self):
        with held(socket.SOCK_STREAM) as busy:
            taken = busy.getsockname()[1]
            good = free_port.kernel_port()
            offered = iter([taken - 1, good])
            self.assertEqual(free_port.pick(candidate=lambda: next(offered)), good)

    def test_skips_a_port_whose_gossip_socket_is_taken(self):
        with held(socket.SOCK_DGRAM) as busy:
            taken = busy.getsockname()[1]
            good = free_port.kernel_port()
            offered = iter([taken, good])
            self.assertEqual(free_port.pick(candidate=lambda: next(offered)), good)

    def test_never_offers_the_last_port(self):
        good = free_port.kernel_port()
        offered = iter([65535, good])
        self.assertEqual(free_port.pick(candidate=lambda: next(offered)), good)

    def test_gives_up_after_the_attempts(self):
        with held(socket.SOCK_STREAM) as busy:
            taken = busy.getsockname()[1]
            with self.assertRaises(RuntimeError):
                free_port.pick(candidate=lambda: taken, attempts=3)


if __name__ == "__main__":
    unittest.main()
