import sys, unittest
from unittest.mock import patch
sys.path.insert(0, 'src')
import main
class SelectionTests(unittest.TestCase):
    def setUp(self): self.rows = list(range(5))
    def test_single(self): self.assertEqual(main.parse_selection('2', self.rows), [1])
    def test_batch(self): self.assertEqual(main.parse_selection('1,3-5,3', self.rows), [0,2,3,4])
    def test_all(self): self.assertEqual(main.parse_selection('all', self.rows), self.rows)
    def test_cancel(self): self.assertEqual(main.parse_selection('', self.rows), [])
    def test_invalid(self):
        for value in ('x','0','6','4-2','1,'):
            with self.assertRaises(ValueError): main.parse_selection(value, self.rows)
    def test_retry(self):
        with patch('builtins.input', side_effect=['invalid','2']):
            self.assertEqual(main.pick(self.rows), [1])
if __name__ == '__main__': unittest.main()
