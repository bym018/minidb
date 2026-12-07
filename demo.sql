CREATE TABLE students (id INT, name TEXT);
INSERT INTO students VALUES (1, '铃');
ALTER TABLE students ADD COLUMN score INT DEFAULT 0;
UPDATE students SET score = 91 WHERE id = 1;
SELECT name, score FROM students WHERE score >= 90;
DELETE FROM students WHERE id = 1;
ALTER TABLE students DROP COLUMN score;
DROP TABLE students;
