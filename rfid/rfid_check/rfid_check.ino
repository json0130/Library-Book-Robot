// RFID wiring check: upload this, open Tools > Serial Monitor at 9600 baud, and read what it says.
//
//   "rfid_check running"                 the upload worked and the Serial Monitor is right (if you see nothing at all: wrong
//                                        port, wrong baud, or the upload failed)
//   "reader version 0x92" (or 0x91, 0x88, 0xB2 ...)   the Arduino talks to the MFRC522: the wiring is fine
//   "reader version 0x00" or "0xFF"     the Arduino cannot talk to the reader: check 3.3V, GND, SDA->D10, SCK->D13,
//                                        MOSI->D11, MISO->D12, RST->D9 (and that the header pins are soldered)
//   "TAG 1D 5C 7B 36"                    a tag was read
//
// When it works, upload rfid/rfid_uid.ino again (the one the robot uses).

#include <SPI.h>
#include <MFRC522.h>

#define SS_PIN 10
#define RST_PIN 9
MFRC522 mfrc522(SS_PIN, RST_PIN);

unsigned long lastReport = 0;

void setup() {
  Serial.begin(9600);
  while (!Serial) {}
  Serial.println("rfid_check running");
  SPI.begin();
  mfrc522.PCD_Init();
}

void loop() {
  if (millis() - lastReport > 2000) {
    lastReport = millis();
    byte v = mfrc522.PCD_ReadRegister(MFRC522::VersionReg);
    Serial.print("reader version 0x");
    Serial.print(v, HEX);
    if (v == 0x00 || v == 0xFF) {
      Serial.println("  -> NO READER: check the wiring (3.3V, GND, D9-D13)");
      mfrc522.PCD_Init();               // try again, in case it was plugged in late
    } else {
      Serial.println("  -> reader OK, hold a tag to it");
    }
  }
  if (mfrc522.PICC_IsNewCardPresent() && mfrc522.PICC_ReadCardSerial()) {
    Serial.print("TAG");
    for (byte i = 0; i < mfrc522.uid.size; i++) {
      Serial.print(mfrc522.uid.uidByte[i] < 0x10 ? " 0" : " ");
      Serial.print(mfrc522.uid.uidByte[i], HEX);
    }
    Serial.println();
    mfrc522.PICC_HaltA();
    mfrc522.PCD_StopCrypto1();
  }
}
