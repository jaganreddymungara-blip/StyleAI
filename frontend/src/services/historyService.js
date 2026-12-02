import axios from "axios";
import { API_BASE_URL } from "../config/api";

const getToken = () => {
  const token = localStorage.getItem("token");

  if (!token) {
    throw new Error("Please login again.");
  }

  return token;
};

// =====================================================
// GET HISTORY
// =====================================================

export const getHistory = async () => {
  const token = getToken();

  const response = await axios.get(
    `${API_BASE_URL}/history/`,
    {
      headers: {
        Authorization: `Bearer ${token}`,
      },
    }
  );

  return response.data;
};

// =====================================================
// DELETE ONE HISTORY ITEM
// =====================================================

export const deleteHistory = async (historyId) => {
  const token = getToken();

  const response = await axios.delete(
    `${API_BASE_URL}/history/${historyId}`,
    {
      headers: {
        Authorization: `Bearer ${token}`,
      },
    }
  );

  return response.data;
};

// =====================================================
// CLEAR ALL HISTORY
// =====================================================

export const clearHistory = async () => {
  const token = getToken();

  const response = await axios.delete(
    `${API_BASE_URL}/history/`,
    {
      headers: {
        Authorization: `Bearer ${token}`,
      },
    }
  );

  return response.data;
};