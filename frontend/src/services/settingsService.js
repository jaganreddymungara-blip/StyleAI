import axios from "axios";
import { API_BASE_URL } from "../config/api";


// =====================================================
// GET AUTH TOKEN
// =====================================================

const getToken = () => {

  const token = localStorage.getItem("token");

  if (!token) {
    throw new Error(
      "Authentication token not found."
    );
  }

  return token;
};


// =====================================================
// AUTH HEADERS
// =====================================================

const getAuthHeaders = () => {

  return {
    Authorization: `Bearer ${getToken()}`,
  };
};


// =====================================================
// CHANGE PASSWORD
// =====================================================

export const changePassword = async ({
  currentPassword,
  newPassword,
}) => {

  const response = await axios.put(
    `${API_BASE_URL}/auth/change-password`,
    {
      current_password: currentPassword,
      new_password: newPassword,
    },
    {
      headers: {
        ...getAuthHeaders(),
        "Content-Type": "application/json",
      },
    }
  );

  return response.data;
};


// =====================================================
// DELETE ACCOUNT
// =====================================================

export const deleteAccount = async () => {

  const response = await axios.delete(
    `${API_BASE_URL}/auth/account`,
    {
      headers: getAuthHeaders(),
    }
  );

  return response.data;
};