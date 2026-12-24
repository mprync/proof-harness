-- What the shop sold today, and the total that the night job writes.
CREATE TABLE sale (amount DECIMAL(12, 2), cancelled BOOLEAN);
CREATE TABLE day (total DECIMAL(12, 2), sales BIGINT);
